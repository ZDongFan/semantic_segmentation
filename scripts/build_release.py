"""只从源码白名单构建，保留已有的无关文件和所有用户环境。"""
import json
import os
from pathlib import Path
import shutil
import tempfile
import zipfile

from verify_release import ROOT, DIST, PLUGIN, DOCS, sources, verify, checked, sha


def build():
    version, files = sources()
    DIST.mkdir(exist_ok=True)
    checked(DIST)
    with tempfile.TemporaryDirectory(dir=DIST) as temp:
        stage = Path(temp)
        package = stage / f"LandCoverClassification-{version}.zip"
        with zipfile.ZipFile(package, "x", zipfile.ZIP_DEFLATED) as archive:
            for name, source in sorted(files.items()):
                dest = stage / PLUGIN / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
                archive.write(dest, dest.relative_to(stage))
        manifest = verify(package)
        (stage / "release-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")
        for name, source in DOCS.items():
            shutil.copyfile(checked(ROOT / source), stage / name)
        sums = "".join(f"{sha(p)}  {p.name}\n" for p in sorted(stage.iterdir()) if p.is_file())
        (stage / "SHA256SUMS.txt").write_text(sums, encoding="utf8")
        for file in stage.iterdir():
            if file.is_file():
                os.replace(file, DIST / file.name)
        print(DIST / package.name, manifest["sha256"])


if __name__ == "__main__":
    build()
