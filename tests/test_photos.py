import io

from PIL import Image

from pdc import images, photos


def test_name_key():
    assert photos.name_key("Sebastian Białecki") == "sebastianbialecki"
    assert photos.name_key("William O'Connor") == "williamoconnor"


def test_bundled_and_resolve():
    b = photos.bundled()
    assert len(b) == 115 and b["lukelittler"] == "Luke Littler"
    assert photos.resolve("Luke Littler", b) == "lukelittler"
    assert photos.resolve("Littler", b) == "lukelittler"           # basta il cognome
    assert photos.resolve("Smith", b) is None              # Michael e Ross: ambiguo
    assert photos.resolve("Ross Smith", b) == "rosssmith"
    assert photos.resolve("Fallon Sherrock", b) == "fallonsherrock"
    assert photos.resolve("Henry Coates", b) is None


def test_vs_image_size():
    png = images.vs_image("ven 11 dicembre · 1° turno", ("Luke Littler", "ENG", photos.bundled_bytes("lukelittler")),
                          ("Fallon Sherrock", "ENG", None))
    assert Image.open(io.BytesIO(png)).size == (1280, 720)
