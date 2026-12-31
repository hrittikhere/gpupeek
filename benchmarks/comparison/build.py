"""Generate two independent backfills in a new scratch directory."""

import json
import os
import platform
import sqlite3
import subprocess
import time
from pathlib import Path

from fixture import generate


def build():
    root = Path.cwd()
    if any(root.iterdir()):
        raise SystemExit("Use an empty scratch directory")
    end = (int(time.time()) // 7200 - 4) * 7200
    promtool = Path(os.environ["PROMETHEUS"]).with_name("promtool")
    hashes = set()
    for step in (60, 30):
        folder = root / str(step)
        folder.mkdir()
        os.chdir(folder)
        info = generate(step, end)
        hashes.add(info["shared_raw_sha256"])
        subprocess.run(
            [promtool, "tsdb", "create-blocks-from", "openmetrics", "test.om", "tsdb"],
            check=True,
            env={"HOME": str(folder)},
        )
        blocks = list(Path("tsdb").glob("*/meta.json"))
        stats = [json.loads(p.read_text())["stats"] for p in blocks]
        samples = sum(x["numSamples"] for x in stats)
        assert samples == (4 * info["gpus"] + 3) * info["samples"]
        info.update(
            python=platform.python_version(),
            sqlite=sqlite3.sqlite_version,
            platform=platform.platform(),
            blocks=len(stats),
            tsdb_samples=samples,
            tsdb_bytes=sum(
                f.stat().st_size for p in blocks for f in p.parent.rglob("*") if f.is_file()
            ),
        )
        Path("build.json").write_text(json.dumps(info, indent=2))
        print(info, flush=True)
    assert len(hashes) == 1
    os.chdir(root)


if __name__ == "__main__":
    build()
