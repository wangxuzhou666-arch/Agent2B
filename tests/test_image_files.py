"""The image check allows only the Next.js adapter, never a native library."""

import subprocess
from pathlib import Path


def test_image_files():
    guard = Path(__file__).resolve().parents[1] / "scripts" / "image-files.awk"
    wrapper = "app/node_modules/next/dist/server/image-optimizer/sharp.js"
    rejected = ["app/node_modules/sharp/index.js", "app/@img/linux.node",
                "app/libvips.so", wrapper + ".node", "sharp/" + wrapper,
                "app/a path/libSHARP.so", "app/other/sharp.js"]
    listing = "".join(f"-rw-r--r-- root 12 {p}\n" for p in [wrapper, *rejected])
    result = subprocess.run(["awk", "-f", str(guard)], input=listing, text=True,
                            capture_output=True, check=True)
    assert result.stdout.splitlines() == [p.split()[-1] for p in rejected]
