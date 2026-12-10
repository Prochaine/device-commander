"""Převod obrázku (JPEG z kamery) na text do terminálu: ASCII art, barevné ASCII nebo barevné půlbloky."""

from __future__ import annotations

from io import BytesIO

from rich.text import Text

MODES = ["blocks", "ascii", "color"]  # první = výchozí
MODE_LABEL = {"ascii": "ASCII", "color": "barevné ASCII", "blocks": "barevné bloky"}
# od tmavé po světlou (terminál má tmavé pozadí - hustý znak = světlé místo)
RAMP = " .'`^\",:;Il!i><~+_-?][}{1)(|\\/tfjrxnuvczXYUJCLQ0OZmwqpdbkhao*#MW&8%B@$"
CELL_ASPECT = 0.5  # znak je zhruba dvakrát vyšší než širší


class ImageError(Exception):
    pass


def _load(data: bytes):  # noqa: ANN202 - PIL.Image
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise ImageError("chybí knihovna Pillow - spusťte znovu ./lc.sh (doinstaluje ji)") from None
    try:
        img = Image.open(BytesIO(data))
        img.load()
    except Exception as e:  # noqa: BLE001 - poškozený / jiný formát
        raise ImageError(f"obrázek nelze načíst: {e}") from None
    return ImageOps.exif_transpose(img).convert("RGB")


def fit(w: int, h: int, cols: int, rows: int) -> tuple[int, int]:
    """Velikost v znacích (šířka, výška), aby obraz zachoval poměr stran a vešel se do cols × rows."""
    aspect = w / h if h else 1.0
    cw = cols
    ch = max(1, round(cw / aspect * CELL_ASPECT))
    if ch > rows:
        ch = rows
        cw = max(1, round(ch * aspect / CELL_ASPECT))
    return min(cw, cols), ch


def render(data: bytes, cols: int, rows: int, mode: str = "ascii") -> tuple[Text, tuple[int, int]]:
    """JPEG/PNG -> Rich Text. Vrací (text, původní rozměr obrázku)."""
    from PIL import Image, ImageOps

    img = _load(data)
    size = img.size
    cw, ch = fit(img.width, img.height, max(4, cols), max(2, rows))
    if mode == "blocks":
        small = img.resize((cw, ch * 2), Image.LANCZOS)
        px = small.load()
        t = Text(no_wrap=True, overflow="crop")
        for y in range(ch):
            for x in range(cw):
                top, bot = px[x, 2 * y], px[x, 2 * y + 1]
                t.append("▀", style=f"#{top[0]:02x}{top[1]:02x}{top[2]:02x} on #{bot[0]:02x}{bot[1]:02x}{bot[2]:02x}")
            if y < ch - 1:
                t.append("\n")
        return t, size

    small = img.resize((cw, ch), Image.LANCZOS)
    gray = ImageOps.autocontrast(small.convert("L"), cutoff=1)  # ASCII potřebuje kontrast
    g = gray.load()
    n = len(RAMP) - 1
    if mode == "ascii":
        lines = ["".join(RAMP[g[x, y] * n // 255] for x in range(cw)) for y in range(ch)]
        return Text("\n".join(lines), style="#e0e0e0", no_wrap=True, overflow="crop"), size
    px = small.load()
    t = Text(no_wrap=True, overflow="crop")
    for y in range(ch):
        run_style, run = "", []
        for x in range(cw):
            r, gg, b = px[x, y]
            # trochu zesvětlit, ať jsou tmavé znaky na černém pozadí vidět
            style = f"#{min(255, r + 40):02x}{min(255, gg + 40):02x}{min(255, b + 40):02x}"
            c = RAMP[g[x, y] * n // 255]
            if style != run_style and run:
                t.append("".join(run), style=run_style)
                run = []
            run_style = style
            run.append(c)
        if run:
            t.append("".join(run), style=run_style)
        if y < ch - 1:
            t.append("\n")
    return t, size
