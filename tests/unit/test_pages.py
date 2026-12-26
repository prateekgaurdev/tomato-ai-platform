"""Mistakes in the page scripts that the API tests cannot see."""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).parents[2] / "tomato"
FILES = [*ROOT.glob("*/static/*.js"), *ROOT.glob("*/templates/*.html")]


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_no_field_hides_a_property_of_its_form(f):
    """<select name="dataset"> makes form.dataset return the select, and every data-* lookup on the form breaks."""
    assert not re.findall(r'name="(dataset|elements|submit|reset|action|method|closest|onsubmit)"', f.read_text(encoding="utf8"))
