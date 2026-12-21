"""Build the run kit zip for another computer: python final_c0/build_kit.py [stage_dir]
-> final_c0/run_kit_<date>.zip  (README_FIRST, STRATEGY_LOGIC.md, picks.csv, install.ps1, requirements, bt_files/, pine/)"""
import shutil
import sys
import zipfile
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent; ROOT = HERE.parent; BT = ROOT.parent
CODE = ["box/box_backtest.py", "others/orb_backtest.py", "patterns/patterns_backtest.py", "triangle/triangle_backtest.py",
        "breakout_study/mfe_study.py", "breakout_study/sweep.py", "breakout_study/strategy_sweep.py",
        "strategies_all/run.py", "strategies_all/realistic.py",
        "strategies_all/grain_search/custom_patterns.py", "strategies_all/grain_search/xfilters.py", "strategies_all/grain_search/make_grain_pine.py",
        "strategies_all/grain_breakout/bk.py",
        "strategies_all/final_c0/collect_c0.py", "strategies_all/final_c0/check_all.py", "strategies_all/final_c0/make_pine_c0.py",
        "strategies_all/final_c0/make_logic_c0.py", "strategies_all/final_c0/build_kit.py", "strategies_all/final_c0/picks.csv",
        "data/iv/VIX.csv"] + [f"data/{m}_1min.parquet" for m in ("KC", "CC", "SB", "ZS", "ZC")]


def main():
    stage = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "_kit_stage"
    if stage.exists(): shutil.rmtree(stage)
    bf = stage / "bt_files"
    for rel in CODE:
        dst = bf / rel; dst.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(BT / rel, dst)
    for f in sorted((ROOT / "yaml").glob("*/final_c0/*.yaml")):
        dst = bf / "strategies_all" / f.relative_to(ROOT); dst.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(f, dst)
    shutil.copytree(HERE / "pine", stage / "pine")
    for f in ("README_FIRST.txt", "install.ps1", "requirements.txt"): shutil.copy2(HERE / "kit" / f, stage / f)
    for f in ("STRATEGY_LOGIC.md", "picks.csv"): shutil.copy2(HERE / f, stage / f)
    out = HERE / f"run_kit_{date.today():%Y-%m-%d}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(stage.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts: z.write(f, f.relative_to(stage).as_posix())
    with zipfile.ZipFile(out) as z:
        bad = z.testzip(); names = z.namelist()
    n_y = sum(1 for n in names if n.endswith(".yaml")); n_p = sum(1 for n in names if n.endswith(".pine"))
    print(f"-> {out}  {out.stat().st_size / 2**20:.1f} MB, {len(names)} files ({n_y} yaml, {n_p} pine), testzip {bad}")


if __name__ == "__main__":
    main()
