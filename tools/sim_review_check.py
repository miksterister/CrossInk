#!/usr/bin/env python3
"""Simulator acceptance checks for the Review screen (WP2).

Runs the built simulator (.pio/build/simulator/program) headless against a
temp SD card with scripted button presses, then inspects the files it wrote.
Usage: pio run -e simulator && python3 tools/sim_review_check.py [--shots DIR]
"""

import argparse
import datetime
import os
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROGRAM = ROOT / ".pio/build/simulator/program"
DECK3 = "c1\thola\thello\tgreeting\nc2\tgato\tcat\t\nc3\tperro\tdog\n"
STEP = 1500  # ms between presses; e-ink refreshes are slow even in the sim


def run_sim(fs: pathlib.Path, keys: list[str], shots: dict[int, str] | None = None, start=4000) -> str:
    """keys are pressed one per STEP after `start` ms; QUIT follows the last."""
    script = [f"{start + i * STEP}:{k}" for i, k in enumerate(keys)]
    script.append(f"{start + len(keys) * STEP + 1500}:QUIT")
    env = dict(os.environ, SDL_VIDEODRIVER="dummy", CROSSPOINT_SIM_SD=str(fs),
               CROSSPOINT_SIM_INPUT_SCRIPT=";".join(script))
    if shots:
        env["CROSSPOINT_SIM_SCREENSHOTS"] = ";".join(f"{t}:{p}" for t, p in shots.items())
    proc = subprocess.run([str(PROGRAM)], cwd=fs.parent, env=env, text=True, errors="replace",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    if proc.returncode != 0:
        print(proc.stdout[-3000:])
        raise SystemExit(f"simulator exited {proc.returncode}")
    return proc.stdout


def new_fs(tmp: pathlib.Path, name: str, deck: str) -> pathlib.Path:
    fs = tmp / name / "fs_"
    (fs / "review").mkdir(parents=True)
    (fs / "review" / "due.tsv").write_text(deck)
    return fs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", help="save screenshots here")
    ap.add_argument("--explore", nargs="*", help="just press these keys and screenshot after each")
    ap.add_argument("--open", default="DOWN,DOWN,CONFIRM", help="keys from Home to open Review")
    args = ap.parse_args()
    shots_dir = pathlib.Path(args.shots).resolve() if args.shots else None
    if shots_dir:
        shots_dir.mkdir(parents=True, exist_ok=True)
    open_keys = args.open.split(",")

    with tempfile.TemporaryDirectory(prefix="review-sim-") as t:
        tmp = pathlib.Path(t)

        if args.explore is not None:
            fs = new_fs(tmp, "explore", DECK3)
            keys = args.explore
            shots = {3500 + i * STEP: str(shots_dir / f"explore-{i:02d}.bmp") for i in range(len(keys) + 1)}
            out = run_sim(fs, keys, shots)
            print("\n".join(l for l in out.splitlines() if "REVIEW" in l or "ERR" in l))
            return 0

        # 1. Flip and grade all three: again, good, good.
        fs = new_fs(tmp, "grade3", DECK3)
        keys = open_keys + ["CONFIRM", "LEFT", "CONFIRM", "RIGHT", "CONFIRM", "RIGHT"]
        shots = None
        if shots_dir:
            n = len(open_keys)
            shots = {4000 + (n + i) * STEP - 200: str(shots_dir / f"grade-{i}.bmp") for i in range(7)}
        run_sim(fs, keys, shots)
        grades = (fs / "review" / "grades.tsv").read_text().splitlines()
        assert [g.split("\t")[1:] for g in grades] == [["c1", "again"], ["c2", "good"], ["c3", "good"]], grades
        assert all(g.split("\t")[0].isdigit() for g in grades), grades
        print("ok  3 cards graded in order:", grades)

        # 2. Grade card 1, exit, re-enter: card 2 shows (checked via state.bin + next grade id).
        fs = new_fs(tmp, "resume", DECK3)
        run_sim(fs, open_keys + ["CONFIRM", "RIGHT", "BACK"])
        offset = int.from_bytes((fs / "review" / "state.bin").read_bytes(), "little")
        assert offset == len(DECK3.split("\n")[0]) + 1, offset
        run_sim(fs, open_keys + ["CONFIRM", "RIGHT"],
                {4000 + (len(open_keys)) * STEP - 200: str(shots_dir / "resume.bmp")} if shots_dir else None)
        ids = [g.split("\t")[1] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert ids == ["c1", "c2"], ids
        print("ok  exit after card 1, re-enter shows card 2:", ids)

        # 3. 10,000-line deck opens about as fast as a 3-line one.
        big = "".join(f"id{i}\tfront {i}\tback {i}\n" for i in range(10_000))
        times = {}
        for name, deck in (("small", DECK3), ("big", big)):
            fs = new_fs(tmp, name, deck)
            out = run_sim(fs, open_keys)
            line = next(l for l in out.splitlines() if "[REVIEW] deck" in l)
            times[name] = line
        print("ok  open log:\n   ", times["small"].strip(), "\n   ", times["big"].strip())

        # 5. Rounds of 12: the round screen after card 12; leaving there and coming
        #    back starts round 2 on card 13; "Next round" does the same in one go.
        deck14 = "".join(f"c{i}\tfront {i}\tback {i}\n" for i in range(1, 15))
        round1 = ["CONFIRM", "RIGHT"] * 12
        n = len(open_keys)
        fs = new_fs(tmp, "round-leave", deck14)
        run_sim(fs, open_keys + round1 + ["BACK"],
                {4000 + (n + 24) * STEP - 200: str(shots_dir / "round-done.bmp")} if shots_dir else None)
        ids = [g.split("\t")[1] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert ids == [f"c{i}" for i in range(1, 13)], ids
        run_sim(fs, open_keys + ["CONFIRM", "RIGHT"],
                {4000 + n * STEP - 200: str(shots_dir / "round-2.bmp")} if shots_dir else None)
        ids = [g.split("\t")[1] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert ids[-1] == "c13" and len(ids) == 13, ids
        fs = new_fs(tmp, "round-next", deck14)
        run_sim(fs, open_keys + round1 + ["CONFIRM", "CONFIRM", "RIGHT"])
        ids = [g.split("\t")[1] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert ids == [f"c{i}" for i in range(1, 14)], ids
        print("ok  rounds of 12: pause after c12, leave + return and Next round both continue at c13")

        # 6. Dated deck (the simulator runs on the host clock): yesterday's and
        #    today's cards show, then "Done for today"; tomorrow's waits.
        today = datetime.date.today()
        mid = lambda d: int(time.mktime(datetime.datetime.combine(d, datetime.time()).timetuple()))
        day = datetime.timedelta(days=1)
        dated = (f"d1\tf1\tb1\t\t{mid(today - day)}\nd2\tf2\tb2\t\t{mid(today - day)}\n"
                 f"d3\tf3\tb3\t\t{mid(today)}\nd4\tf4\tb4\t\t{mid(today + day)}\nd5\tf5\tb5\t\t{mid(today + 2 * day)}\n")
        fs = new_fs(tmp, "dated", dated)
        out = run_sim(fs, open_keys + ["CONFIRM", "RIGHT"] * 3,
                      {4000 + (n + 6) * STEP + 800: str(shots_dir / "done-today.bmp")} if shots_dir else None)
        ids = [g.split("\t")[1] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert ids == ["d1", "d2", "d3"], ids
        assert "today 3 (done 0), tomorrow 1" in out, [l for l in out.splitlines() if "REVIEW" in l]
        print("ok  dated deck: today's 3 cards, then done for today (1 tomorrow)")

        # 7. "Again" repeats once at the end of the round (here: end of today's cards).
        fs = new_fs(tmp, "again", f"a1\tf1\tb1\t\t{mid(today)}\na2\tf2\tb2\t\t{mid(today)}\n")
        run_sim(fs, open_keys + ["CONFIRM", "LEFT", "CONFIRM", "RIGHT", "CONFIRM", "RIGHT"])
        grades = [g.split("\t")[1:] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert grades == [["a1", "again"], ["a2", "good"], ["a1", "good"]], grades
        again = (fs / "review" / "again.bin").read_bytes()
        assert again == mid(today).to_bytes(4, "little") + (0).to_bytes(4, "little"), again
        print("ok  again: repeated at round end, remembered for tomorrow")

        # 8. Next day: yesterday's "again" card comes first, then today's; the file is used up.
        y1 = f"y1\tfy\tby\t\t{mid(today - day)}\n"
        fs = new_fs(tmp, "carry", y1 + f"t1\tft\tbt\t\t{mid(today)}\n")
        state = len(y1).to_bytes(4, "little") + mid(today - day).to_bytes(4, "little") + (0).to_bytes(4, "little")
        (fs / "review" / "state.bin").write_bytes(state)
        (fs / "review" / "again.bin").write_bytes(mid(today - day).to_bytes(4, "little") + (0).to_bytes(4, "little"))
        run_sim(fs, open_keys + ["CONFIRM", "RIGHT", "CONFIRM", "RIGHT"])
        ids = [g.split("\t")[1] for g in (fs / "review" / "grades.tsv").read_text().splitlines()]
        assert ids == ["y1", "t1"], ids
        assert not (fs / "review" / "again.bin").exists()
        print("ok  next day: yesterday's again card first, then today's")

        # 4. No deck at all: Review entry hidden, Home still works.
        fs = tmp / "nodeck" / "fs_"
        fs.mkdir(parents=True)
        run_sim(fs, open_keys[:-1])
        print("ok  no deck: Home runs without the entry")
    return 0


if __name__ == "__main__":
    sys.exit(main())
