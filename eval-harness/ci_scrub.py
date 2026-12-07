"""Replace the AWS account ID in a run folder before it is uploaded as a public artifact.

    python ci_scrub.py <dir> [<dir> ...] --account 123456789012

This repository is public, so Actions artifacts and job summaries can be read
by any signed-in user. The run folder mentions the account ID in ARNs, ECR
image URIs and the S3 bucket name (config.json, run.json, events.jsonl, logs).
Every UTF-8 text file under the given folders has the ID replaced with
<aws-account-id>; files that are not UTF-8 text (.docx, images) are left alone.
Internal copies (S3, CloudWatch, local runs) keep the real values.
"""
import argparse
import re
import sys
from pathlib import Path

PLACEHOLDER = "<aws-account-id>"


def scrub(paths, account):
    if not re.fullmatch(r"\d{12}", account or ""):
        raise SystemExit("--account must be a 12-digit AWS account ID")
    changed = 0
    for root in paths:
        for path in sorted(Path(root).rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if account in text:
                path.write_text(text.replace(account, PLACEHOLDER), encoding="utf-8")
                changed += 1
    return changed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--account", required=True)
    args = ap.parse_args()
    print(f"account ID replaced in {scrub([p for p in args.paths if Path(p).exists()], args.account)} file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
