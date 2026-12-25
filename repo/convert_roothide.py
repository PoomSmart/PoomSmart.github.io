import argparse
from pathlib import Path

from gen.roothide_convert import convert_repo


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert latest in-scope rootless debs to RootHide packages."
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Reconvert existing RootHide debs when they are stale.",
    )
    args = parser.parse_args()
    repo_dir = Path(__file__).resolve().parent
    written = convert_repo(repo_dir, refresh=args.refresh)
    print(f"Converted {len(written)} RootHide packages")


if __name__ == "__main__":
    main()
