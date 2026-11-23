from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

from domain.models import DateRange, Sentido, Trip
from domain.ports import TrackIncompleto
from infrastructure import luca_client
from infrastructure.luca_client import LucaClient


def _ms(iso_utc: str) -> int:
    return int(datetime.fromisoformat(iso_utc).timestamp() * 1000)


def test_fetch_track_queries_each_local_day_filters_and_sorts(monkeypatch):

    monkeypatch.setattr(luca_client, "MIN_PUNTOS_DIA", 0)

    fechas: list[str] = []

    puntos = {
        # 2026-07-06 Lima: 04:00 (fuera, antes del rango), 23:00 y 23:30
        "2026-07-06": [
            {"timestamp_ms": _ms("2026-07-07T04:30:00+00:00"), "latitude": -12.3, "longitude": -77.0, "speed": 5},
            {"timestamp_ms": _ms("2026-07-07T04:00:00+00:00"), "latitude": -12.2, "longitude": -77.0, "speed": 5},
            {"timestamp_ms": _ms("2026-07-06T09:00:00+00:00"), "latitude": -12.0, "longitude": -77.0, "speed": 5},
        ],
        # 2026-07-07 Lima: 00:30 (dentro) y 02:00 (fuera, después del rango)
        "2026-07-07": [
            {"timestamp_ms": _ms("2026-07-07T05:30:00.250+00:00"), "latitude": -12.4, "longitude": -77.0, "speed": 5},
            {"timestamp_ms": _ms("2026-07-07T07:00:00+00:00"), "latitude": -12.5, "longitude": -77.0, "speed": 5},
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        fechas.append(body["fecha"])
        return httpx.Response(200, json={"puntos": puntos[body["fecha"]]})

    client = LucaClient(empresa=1, ruta=2, transport=httpx.MockTransport(handler))

    points = client.fetch_track(
        "A0P736", DateRange(start=datetime(2026, 7, 6, 22, 0), end=datetime(2026, 7, 7, 1, 0))
    )

    assert fechas == ["2026-07-06", "2026-07-07"]
    assert [p.datetime for p in points] == ["2026-07-06T23:00:00", "2026-07-06T23:30:00", "2026-07-07T00:30:00"]
    assert [p.latitude for p in points] == [-12.2, -12.3, -12.4]


def test_puntos_gps_no_reintenta_read_timeout_y_usa_timeout_de_120s():

    llamadas: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        llamadas.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("lento", request=request)

    client = LucaClient(empresa=1, ruta=2, transport=httpx.MockTransport(handler))

    try:
        client.fetch_track("A0P736", DateRange(start=datetime(2026, 7, 6, 8, 0), end=datetime(2026, 7, 6, 9, 0)))
    except httpx.ReadTimeout:
        pass

    assert llamadas == [120.0]


def _dia(n: int) -> list[dict]:
    return [{"timestamp_ms": _ms("2026-07-06T13:00:00+00:00") + i * 1000} for i in range(n)]


def test_cada_placa_dia_se_pide_una_sola_vez():

    pedidos: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pedidos.append(json.loads(request.content)["placa"])
        return httpx.Response(200, json={"puntos": _dia(60)})

    client = LucaClient(empresa=1, ruta=2, transport=httpx.MockTransport(handler))

    for hora in (8, 9, 10):
        client.fetch_track("A5G795", DateRange(start=datetime(2026, 7, 6, hora, 0), end=datetime(2026, 7, 6, hora, 59)))

    assert pedidos == ["A5G795"]


def test_pocos_puntos_lanza_incompleto_y_descartar_vuelve_a_pedir(caplog):

    respuestas = [_dia(1), _dia(60)]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"puntos": respuestas.pop(0)})

    client = LucaClient(empresa=1, ruta=2, transport=httpx.MockTransport(handler))
    rango = DateRange(start=datetime(2026, 7, 6, 0, 0), end=datetime(2026, 7, 6, 23, 59))

    with pytest.raises(TrackIncompleto, match="CVH019"):
        client.fetch_track("CVH019", rango)

    with pytest.raises(TrackIncompleto):
        client.fetch_track("CVH019", rango)

    client.descartar_incompletos()

    assert len(client.fetch_track("CVH019", rango)) == 60
    assert "CVH019 2026-07-06: 1 puntos" in caplog.text


def test_cero_puntos_no_es_incompleto():

    client = LucaClient(empresa=1, ruta=2, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"puntos": []})))

    assert client.fetch_track("X", DateRange(start=datetime(2026, 7, 6, 0, 0), end=datetime(2026, 7, 6, 23, 59))) == []


def _recorrido_nas(paginas: list[dict], pedidos: list[int]):

    def handler(request: httpx.Request) -> httpx.Response:
        page = json.loads(request.content)["page"]
        pedidos.append(page)
        return httpx.Response(200, json=paginas.pop(0))

    return httpx.MockTransport(handler)


def _despacho_nas(inicio_utc: str, items_utc: list[str], sentido: str = "vuelta") -> dict:
    return {
        "tsinitialtrip": _ms(inicio_utc),
        "sentido": sentido,
        "route_id": "1219",
        "items": [{"ts": _ms(t), "lat": -12.0, "lon": -77.0, "speed": 10} for t in items_utc],
    }


DIA = DateRange(start=datetime(2026, 8, 17, 0, 0), end=datetime(2026, 8, 17, 23, 59, 59))


def _viaje(hora: int, minuto: int, sentido: Sentido = Sentido.VUELTA) -> Trip:
    salida = datetime(2026, 8, 17, hora, minuto)
    return Trip(
        placa="CTX485", object_id="CTX485", date_range=DateRange(start=salida, end=salida),
        fechora_ini_viaje=salida, codigo_ruta="12192", sentido=sentido,
    )


def test_fetch_despacho_usa_los_puntos_que_el_nas_asigna_a_cada_despacho():

    pedidos: list[int] = []
    paginas = [
        {"recorrido": {"a": _despacho_nas("2026-08-17T13:46:22+00:00", ["2026-08-17T13:46:33+00:00", "2026-08-17T14:54:31+00:00"])}, "next_page": True},
        {"recorrido": {"b": _despacho_nas("2026-08-17T19:38:51+00:00", ["2026-08-17T19:39:17+00:00", "2026-08-17T21:09:54+00:00"])}, "next_page": False},
    ]

    client = LucaClient(empresa=26, ruta=27, transport=_recorrido_nas(paginas, pedidos))

    trip, points = client.fetch_despacho(_viaje(14, 38), DIA)
    otro, _ = client.fetch_despacho(_viaje(8, 46), DIA)

    assert pedidos == [1, 2]
    assert trip.fechora_ini_viaje == datetime(2026, 8, 17, 14, 38, 51)
    assert trip.date_range.end == datetime(2026, 8, 17, 16, 9, 54)
    assert trip.codigo_ruta == "12192"
    assert [p.datetime for p in points] == ["2026-08-17T14:39:17", "2026-08-17T16:09:54"]
    assert otro.fechora_ini_viaje == datetime(2026, 8, 17, 8, 46, 22)


def test_fetch_despacho_recorta_a_la_ventana():

    paginas = [{"recorrido": {"b": _despacho_nas("2026-08-17T19:38:51+00:00", ["2026-08-17T19:39:17+00:00", "2026-08-17T21:09:54+00:00"])}, "next_page": False}]

    client = LucaClient(empresa=26, ruta=27, transport=_recorrido_nas(paginas, []))

    ventana = DateRange(start=datetime(2026, 8, 17, 0, 0), end=datetime(2026, 8, 17, 15, 0))
    trip, points = client.fetch_despacho(_viaje(14, 38), ventana)

    assert [p.datetime for p in points] == ["2026-08-17T14:39:17"]
    assert trip.date_range.end == datetime(2026, 8, 17, 14, 39, 17)


def test_despacho_que_falta_en_el_nas_es_incompleto_y_se_vuelve_a_pedir():

    pedidos: list[int] = []
    paginas = [
        {"recorrido": {"a": _despacho_nas("2026-08-17T13:46:22+00:00", ["2026-08-17T13:46:33+00:00"])}, "next_page": False},
        {"recorrido": {"b": _despacho_nas("2026-08-17T19:38:51+00:00", ["2026-08-17T19:39:17+00:00"])}, "next_page": False},
    ]

    client = LucaClient(empresa=26, ruta=27, transport=_recorrido_nas(paginas, pedidos))

    with pytest.raises(TrackIncompleto, match="CTX485"):
        client.fetch_despacho(_viaje(14, 38), DIA)

    client.descartar_incompletos()

    _, points = client.fetch_despacho(_viaje(14, 38), DIA)

    assert pedidos == [1, 1]
    assert len(points) == 1


def test_fetch_despacho_tolera_salidas_desfasadas_y_respeta_el_sentido():

    paginas = [{"recorrido": {
        "a": _despacho_nas("2026-08-17T10:54:16+00:00", ["2026-08-17T10:54:30+00:00"], sentido="ida"),
        "b": _despacho_nas("2026-08-17T10:55:30+00:00", ["2026-08-17T10:56:00+00:00", "2026-08-17T10:57:00+00:00"], sentido="vuelta"),
    }, "next_page": False}]

    client = LucaClient(empresa=26, ruta=27, transport=_recorrido_nas(paginas, []))

    trip, points = client.fetch_despacho(_viaje(5, 56, Sentido.IDA), DIA)

    assert trip.fechora_ini_viaje == datetime(2026, 8, 17, 5, 54, 16)
    assert len(points) == 1

    with pytest.raises(TrackIncompleto):
        client.fetch_despacho(_viaje(5, 50, Sentido.VUELTA), DIA)
