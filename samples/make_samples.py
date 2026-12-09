"""Generate synthetic scanned-looking test documents (all data is fictitious)."""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

OUT = Path(__file__).parent
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans{}.ttf"


def font(size, bold=False):
    return ImageFont.truetype(FONT.format("-Bold" if bold else ""), size)


def invoice():
    im = Image.new("RGB", (1654, 2339), "white")
    d = ImageDraw.Draw(im)
    d.text((120, 120), "FACTURE", font=font(72, True), fill="black")
    for i, line in enumerate([
        "Numéro : FA-2026-0042", "Date : 08/12/2026", "Client : Société Exemple SARL",
        "Adresse : 12 rue de la Démonstration, Casablanca",
    ]):
        d.text((120, 270 + i * 60), line, font=font(36), fill="black")
    rows = [("Désignation", "Quantité", "Prix unitaire", "Montant"),
            ("Clavier mécanique", "2", "450,00", "900,00"),
            ("Écran 27 pouces", "1", "2 300,00", "2 300,00"),
            ("Câble réseau", "10", "25,00", "250,00")]
    x, y, widths, h = 120, 600, (640, 240, 280, 260), 80
    for r, row in enumerate(rows):
        cx = x
        for cell, w in zip(row, widths, strict=True):
            d.rectangle((cx, y, cx + w, y + h), outline="black", width=2)
            d.text((cx + 20, y + 20), cell, font=font(32, r == 0), fill="black")
            cx += w
        y += h
    for i, line in enumerate(["Total HT : 3 450,00 MAD", "TVA (20%) : 690,00 MAD",
                              "Total TTC : 4 140,00 MAD"]):
        d.text((1000, 1000 + i * 60), line, font=font(36, i == 2), fill="black")
    im.save(OUT / "invoice_fr.png")


def arabic():
    im = Image.new("RGB", (1654, 900), "white")
    d = ImageDraw.Draw(im)
    for i, line in enumerate(["فاتورة رقم 42", "التاريخ: 08/12/2026",
                              "المبلغ الإجمالي: 4140 درهم"]):
        d.text((1534, 120 + i * 110), line, font=font(48), fill="black",
               anchor="ra", direction="rtl")
    im.save(OUT / "receipt_ar.png")


if __name__ == "__main__":
    invoice()
    if features.check("raqm"):
        arabic()
