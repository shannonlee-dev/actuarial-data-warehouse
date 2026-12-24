"""생성 데이터셋을 모두 data/ 아래에 쓰고, 계약 데이터셋의 마감 결과를 results/에 쓴다.

    python3 generate.py
    python3 generate.py --large     # 10만 건 두 벌만 var/data/, var/results/에 쓴다

10만 건은 원천만 한 벌에 약 850MB라 저장소에 넣지 않는다.
"""
import argparse
from pathlib import Path

import close
from generator.assets import build_assets
from generator.dataset import build_dataset, iter_dataset, write_assets, write_dataset

ROOT = Path(__file__).resolve().parent
# (폴더명, 관찰 전 계약 수, 관찰 중 계약 수, 시드, 변형, 데이터 버전)
DATASETS = (
    ("dev100", 45, 55, 13100, "control", "dev100-v1"),
    ("full1000-control", 450, 550, 13000, "control", "full1000-control-v1"),
    ("full1000-shifted", 450, 550, 13000, "shifted", "full1000-shifted-v1"),
)
LARGE_DATASETS = (
    ("full100k-control", 45_000, 55_000, 13200, "control", "full100k-control-v1"),
    ("full100k-shifted", 45_000, 55_000, 13200, "shifted", "full100k-shifted-v1"),
)
ASSET_SEED, ASSET_VERSION = 13500, "assets-v1"


def write_large(datasets, data_dir: Path, results_dir: Path) -> None:
    """큰 데이터셋을 하나씩 data_dir/<이름>에 쓰고 마감 결과를 results_dir/<이름>에 쓴다."""
    for name, n_pre, n_new, seed, variant, version in datasets:
        folder = Path(data_dir) / name
        # 단계마다 몇 분씩 걸리므로 시작하기 전에 알린다. 파일로 돌려도 바로 보이게 비운다
        print(f"{name}: 원천 CSV를 만든다({n_pre + n_new:,}건)", flush=True)
        write_dataset(iter_dataset(n_pre, n_new, seed, variant), folder, version)
        print(f"{name}: 적재하고 마감한다", flush=True)
        close.main([str(folder), "--out", str(Path(results_dir) / name)])


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="합성 데이터셋과 마감 결과를 만든다.")
    parser.add_argument("--large", action="store_true",
                        help="10만 건 두 벌만 var/ 아래에 만든다")
    if parser.parse_args(argv).large:
        write_large(LARGE_DATASETS, ROOT / "var" / "data", ROOT / "var" / "results")
        return
    data = ROOT / "data"
    for name, n_pre, n_new, seed, variant, version in DATASETS:
        write_dataset(build_dataset(n_pre, n_new, seed, variant), data / name, version)
    write_assets(build_assets(ASSET_SEED), data / "assets", ASSET_VERSION)
    for name, *_ in DATASETS:
        close.main([str(data / name)])


if __name__ == "__main__":
    main()
