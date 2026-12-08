"""Regenerate/check the isolated companion's Media contract from the backend."""
from pathlib import Path
import argparse

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "aos/services/media"
TARGET = ROOT / "infra/video-processing/app"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for name in ("media_formats.py", "video_container_probe.py"):
        expected = (SOURCE / name).read_text().replace("from aos.services.media.media_formats import", "from app.media_formats import")
        destination = TARGET / name
        if args.check:
            if not destination.exists() or destination.read_text() != expected:
                raise SystemExit(f"Media contract drift: {destination}")
        else:
            destination.write_text(expected)


if __name__ == "__main__":
    main()
