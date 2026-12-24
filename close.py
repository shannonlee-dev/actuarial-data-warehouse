"""마감 실행 CLI.

    python3 close.py <dataset_dir> [--with <batch_dir>] [--out <dir>]

기본 출력 폴더는 results/<데이터셋 폴더명>이고, --with를 주면 results/<데이터셋>-with-errors다.
입력이 없거나 잘못되면 결과를 쓰지 않고 한 줄로 알린 뒤 종료 코드 1로 끝난다.
"""
import argparse
from pathlib import Path

from closing.close import run_closes, write_results
from closing.load import InputError

ROOT = Path(__file__).resolve().parent


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="원천 CSV를 적재하고 마감 목록의 마감을 실행한다.")
    parser.add_argument("dataset_dir", type=Path)
    parser.add_argument("--with", dest="batches", type=Path, action="append", default=[],
                        help="함께 적재할 추가 배치 폴더(여러 번 줄 수 있다)")
    parser.add_argument("--out", type=Path,
                        help="결과 폴더. 이 폴더에 있던 snapshot_*.csv는 지우고 새로 쓴다")
    args = parser.parse_args(argv)

    name = args.dataset_dir.resolve().name
    out = args.out or ROOT / "results" / (f"{name}-with-errors" if args.batches else name)
    try:
        run = run_closes(args.dataset_dir, args.batches)
    except InputError as e:
        parser.exit(1, f"마감하지 못했다: {e}\n")
    write_results(run, out)

    print(f"{name} 마감 {len(run.closes)}건 → {out}")
    for row in run.summary:
        print(f"{row['close_id']:<22} {row['status']}  원천 {row['source_rows']:>6}"
              f"  통과 {row['passed_rows']:>6}  격리 {row['quarantined_rows']:>4}"
              f"  유지 {row['in_force']:>5}  납입 중 {row['paying']:>5}"
              f"  {row['paying_premium_krw']:>13,}원")


if __name__ == "__main__":
    main()
