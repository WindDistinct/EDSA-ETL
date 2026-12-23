from __future__ import annotations

from dataclasses import replace

import pytest

from domain.rules import kilometraje, lecturas_odometro
from tests.conftest import point


def _points(*lecturas):
    return [replace(point(f"2026-07-06T09:00:{s:02d}"), odometer_km=km) for s, km in lecturas]


@pytest.mark.parametrize(
    ("lecturas", "esperado"),
    [
        ([(0, 100.0), (1, 100.4), (2, 101.1)], 1.1),
        ([(2, 101.1), (0, 100.0), (1, 100.4)], 1.1),  # desordenados
        ([(0, 100.0), (1, 100.4), (1, 100.2)], 0.4),  # mismo segundo
        ([(0, None), (1, 100.0), (2, None), (3, 102.0)], 2.0),
        ([(0, 100.0), (1, 100.0)], 0.0),  # detenido
        ([(0, 100.0), (1, 5.0), (2, 6.0)], None),  # reinicio
        ([(0, 100.0)], None),
        ([], None),
    ],
)
def test_kilometraje(lecturas, esperado):
    assert kilometraje(lecturas_odometro(_points(*lecturas))) == esperado
