"""생성 데이터셋을 모두 data/ 아래에 쓰고, 계약 데이터셋의 마감 결과를 results/에 쓴다.

    python3 generate.py
"""
from pathlib import Path

import close
from generator.assets import build_assets
from generator.dataset import build_dataset, write_assets, write_dataset

ROOT = Path(__file__).resolve().parent
# (폴더명, 관찰 전 계약 수, 관찰 중 계약 수, 시드, 변형, 데이터 버전)
DATASETS = (
    ("dev100", 45, 55, 13100, "control", "dev100-v1"),
    ("full1000-control", 450, 550, 13000, "control", "full1000-control-v1"),
    ("full1000-shifted", 450, 550, 13000, "shifted", "full1000-shifted-v1"),
)
ASSET_SEED, ASSET_VERSION = 13500, "assets-v1"


def main() -> None:
    data = ROOT / "data"
    for name, n_pre, n_new, seed, variant, version in DATASETS:
        write_dataset(build_dataset(n_pre, n_new, seed, variant), data / name, version)
    write_assets(build_assets(ASSET_SEED), data / "assets", ASSET_VERSION)
    for name, *_ in DATASETS:
        close.main([str(data / name)])


if __name__ == "__main__":
    main()
