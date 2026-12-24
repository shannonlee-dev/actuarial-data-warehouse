"""생성 데이터셋을 모두 data/ 아래에 쓰고, 계약 데이터셋의 마감 결과를 results/에 쓴다.

    python3 generate.py
    python3 generate.py --large     # 10만 건 두 벌만 var/data/, var/results/에 쓴다

10만 건은 원천만 한 벌에 약 880MB라 저장소에 넣지 않는다. 대신 원천의 해시(data/full100k.sha256)와
마감 요약 4개(results/full100k-*/)를 저장소에 쓴다. 다시 만들면 이 파일들도 새로 쓰므로, 같은 결과인지는
커밋된 것과 비교해서 확인한다.

    git diff --exit-code HEAD -- data/full100k.sha256 results/full100k-control results/full100k-shifted
"""
import argparse
import hashlib
import shutil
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
# 저장소에 넣는 마감 결과. 계약별 스냅샷과 사건 인계 파일은 커서 뺀다
LARGE_SUMMARIES = ("close_summary.csv", "rollforward.csv", "reclose_diff.csv", "quarantine.csv")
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def publish_large(datasets, root: Path) -> None:
    """root/var에 만든 큰 데이터셋의 원천 해시와 마감 요약을 저장소에 넣을 자리에 쓴다.

    해시 파일은 `sha256sum -c`가 읽는 형식이다. 방금 새로 쓴 해시이므로 그 명령은 var/의 파일이
    그 뒤로 바뀌지 않았는지만 알려 준다. 전에 납품한 것과 같은지는 git diff로 본다.
    """
    names = [name for name, *_ in datasets]
    paths = sorted(p for name in names for p in (root / "var" / "data" / name).glob("*.csv"))
    lines = [f"{_sha256(p)}  {p.relative_to(root).as_posix()}\n" for p in paths]
    out = root / "data" / "full100k.sha256"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(lines), encoding="utf-8", newline="\n")
    for name in names:
        folder = root / "results" / name
        folder.mkdir(parents=True, exist_ok=True)
        for summary in LARGE_SUMMARIES:
            shutil.copyfile(root / "var" / "results" / name / summary, folder / summary)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="합성 데이터셋과 마감 결과를 만든다.")
    parser.add_argument("--large", action="store_true",
                        help="10만 건 두 벌만 var/ 아래에 만든다")
    if parser.parse_args(argv).large:
        write_large(LARGE_DATASETS, ROOT / "var" / "data", ROOT / "var" / "results")
        publish_large(LARGE_DATASETS, ROOT)
        return
    data = ROOT / "data"
    for name, n_pre, n_new, seed, variant, version in DATASETS:
        write_dataset(build_dataset(n_pre, n_new, seed, variant), data / name, version)
    write_assets(build_assets(ASSET_SEED), data / "assets", ASSET_VERSION)
    for name, *_ in DATASETS:
        close.main([str(data / name)])


if __name__ == "__main__":
    main()
