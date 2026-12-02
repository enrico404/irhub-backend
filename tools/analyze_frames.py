import sys
from pathlib import Path

from app.services.frame_analysis import analyze_path


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    path = Path(args[1]) if len(args) > 1 else Path("tools/fixtures/captures.jsonl")
    report = analyze_path(path)
    print(f"frames {report.total}")
    for name, count in report.checksum_matches.items():
        print(f"{name} {count}/{report.total}")
    print("consistent " + ",".join(report.consistent))
    print("varying " + ",".join(str(index) for index in report.varying_indexes))
    if report.pulse_matches is not None:
        print(f"pulses {report.pulse_matches}/{report.total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
