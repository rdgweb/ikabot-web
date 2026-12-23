"""N-411: writes static/css/themes.css from the palettes in core/themes.py; --convert first turns new fixed colours of
the templates into variables."""
from django.core.management.base import BaseCommand

from core import themes


class Command(BaseCommand):
    help = "Gera a folha de estilo dos temas do hub"

    def add_arguments(self, parser):
        parser.add_argument("--convert", action="store_true")

    def handle(self, *args, **options):
        changed = 0
        if options["convert"]:
            for path in themes.sources():
                raw = path.read_bytes().decode("utf-8")
                new = themes.convert(raw, sidebar=path.as_posix().endswith(themes.SIDEBAR_FILES))
                if new != raw:
                    path.write_bytes(new.encode("utf-8"))
                    changed += 1
        themes.THEMES_CSS.write_text(themes.stylesheet(), encoding="utf-8", newline="\n")
        self.stdout.write(f"{changed} arquivo(s) convertido(s); themes.css {themes.THEMES_CSS.stat().st_size // 1024} KB")
