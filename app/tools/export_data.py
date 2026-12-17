"""Полная выгрузка данных в zip: python -m app.tools.export_data [куда сохранить]
В Docker: docker compose exec bot python -m app.tools.export_data /state/export.zip, затем docker compose cp bot:/state/export.zip ."""
import asyncio
import sys
from datetime import datetime
from pathlib import Path

from app.core.export import build_export_zip


async def main(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(await build_export_zip())
    return destination


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("backups") / f"export-{datetime.now():%Y%m%d-%H%M%S}.zip"
    print(f"Выгрузка сохранена: {asyncio.run(main(target))}")
