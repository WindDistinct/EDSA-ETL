from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import httpx

from config import settings
from domain.models import DateRange, Sentido, TrackPoint, Trip, Vehicle
from domain.ports import TrackIncompleto
from domain.tiempo import LOCAL_TZ, to_local
from infrastructure.http_retry import RateGate, request_with_retry

logger = logging.getLogger(__name__)

MIN_PUNTOS_DIA = 50

DIAS_EN_CACHE = 64

TOLERANCIA_SALIDA = timedelta(minutes=3)

_GPS_TIMEOUT = httpx.Timeout(30.0, read=120.0)

_GPS_SLOTS = threading.Semaphore(settings.luca_gps_concurrency)


def _local_dates_between(start: datetime, end: datetime) -> list[str]:
    start_local = to_local(start).date()
    end_local = to_local(end).date()

    dates = []
    current = start_local

    while current <= end_local:
        dates.append(current.isoformat())
        current += timedelta(days=1)

    return dates


def _sospechoso(puntos: list) -> bool:
    return 0 < len(puntos) < MIN_PUNTOS_DIA


def _instante(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, tz=LOCAL_TZ)


def _track_point(instante: datetime, latitude, longitude, speed) -> TrackPoint:
    return TrackPoint(
        datetime=instante.replace(tzinfo=None).isoformat(timespec="seconds"),
        latitude=latitude,
        longitude=longitude,
        speed=speed,
    )




class LucaClient:
    def __init__(
        self,
        empresa: int,
        ruta: int,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._empresa = empresa
        self._ruta = ruta

        headers = {"x-api-key": settings.luca_api_key}
        if settings.luca_login_cookie:
            headers["Cookie"] = settings.luca_login_cookie

        self._client = httpx.Client(
            base_url=settings.luca_base_url,
            headers=headers,
            timeout=30.0,
            transport=transport,
        )

        self._gate = RateGate()

        self._lock = threading.Lock()
        self._dias: OrderedDict[tuple[str, str, str], Any] = OrderedDict()
        self._dia_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._incompletos: set[tuple[str, str, str]] = set()

    def close(self) -> None:
        self._client.close()

    def _post(self, endpoint: str, json: dict[str, Any]) -> httpx.Response:
        return request_with_retry(self._client, "POST", endpoint, json=json, gate=self._gate)

    def _post_nas(self, endpoint: str, json: dict[str, Any]) -> dict[str, Any]:

        with _GPS_SLOTS:
            response = request_with_retry(
                self._client,
                "POST",
                endpoint,
                json=json,
                gate=self._gate,
                max_attempts=2,
                retry_on_timeout=False,
                timeout=_GPS_TIMEOUT,
            )

        response.raise_for_status()

        return response.json()

    def _pedir_dia(self, placa: str, fecha: str) -> list[dict[str, Any]]:

        puntos = self._post_nas(
            "/reportes/generar_reporte_puntos_gps",
            {"empresa": self._empresa, "ruta": self._ruta, "placa": placa, "fecha": fecha},
        ).get("puntos", [])

        if _sospechoso(puntos):
            logger.warning("[POCOS_PUNTOS] luca -> %s %s: %d puntos (< %d).", placa, fecha, len(puntos), MIN_PUNTOS_DIA)

        return puntos

    def _pedir_recorrido(self, placa: str, fecha: str) -> list[tuple[datetime, Sentido | None, list[dict[str, Any]]]]:

        despachos = []
        page = 1

        while True:

            body = self._post_nas(
                "/reportes/generar_reporte_recorrido",
                {"empresa": self._empresa, "ruta": self._ruta, "placa": placa, "fecha": fecha, "page": page},
            )

            for despacho in (body.get("recorrido") or {}).values():
                inicio = _instante(despacho["tsinitialtrip"]).replace(tzinfo=None)
                despachos.append((inicio, Sentido.try_parse(despacho.get("sentido")), despacho.get("items", [])))

            if not body.get("next_page"):
                break

            page += 1

        logger.info("[OK] luca -> recorrido %s %s: %d despachos en el NAS.", placa, fecha, len(despachos))

        return despachos

    def _cacheado(self, key: tuple[str, str, str], cargar: Callable[[], Any]) -> Any:

        with self._lock:
            key_lock = self._dia_locks.setdefault(key, threading.Lock())

        with key_lock:

            with self._lock:
                valor = self._dias.get(key)
                if valor is not None:
                    self._dias.move_to_end(key)
                    return valor

            valor = cargar()

            with self._lock:
                self._dias[key] = valor
                while len(self._dias) > DIAS_EN_CACHE:
                    self._dias.popitem(last=False)

            return valor

    def _marcar_incompleto(self, key: tuple[str, str, str]) -> None:
        with self._lock:
            self._incompletos.add(key)

    def _puntos_dia(self, placa: str, fecha: str) -> list[dict[str, Any]]:
        return self._cacheado(("gps", placa, fecha), lambda: self._pedir_dia(placa, fecha))

    def descartar_incompletos(self) -> None:

        with self._lock:
            for key in self._incompletos:
                self._dias.pop(key, None)
            self._incompletos.clear()

    def fetch_despacho(self, trip: Trip, window: DateRange) -> tuple[Trip, list[TrackPoint]]:
        """
        Puntos de un despacho tal como los agrupa el NAS
        (/reportes/generar_reporte_recorrido), recortados a la ventana. El
        despacho del NAS es el del mismo sentido con la salida (tsinitialtrip)
        más cercana, a lo sumo TOLERANCIA_SALIDA; el viaje vuelve con esa
        salida exacta y el rango de sus puntos.
        """

        salida = trip.fechora_ini_viaje
        fecha = salida.date().isoformat()
        key = ("recorrido", trip.object_id, fecha)

        despachos = self._cacheado(key, lambda: self._pedir_recorrido(trip.object_id, fecha))

        candidatos = [
            d for d in despachos
            if abs(d[0] - salida) <= TOLERANCIA_SALIDA and (trip.sentido is None or d[1] in (None, trip.sentido))
        ]

        if not candidatos:
            self._marcar_incompleto(key)
            raise TrackIncompleto(f"El NAS no devolvió el recorrido del despacho de {trip.placa} de las {salida:%Y-%m-%d %H:%M}")

        inicio, _, items = min(candidatos, key=lambda d: abs(d[0] - salida))

        desde = to_local(window.start)
        hasta = to_local(window.end)

        points = sorted(
            (
                (item["ts"], _track_point(_instante(item["ts"]), item.get("lat"), item.get("lon"), item.get("speed")))
                for item in items
                if desde <= _instante(item["ts"]) <= hasta
            ),
            key=lambda pair: pair[0],
        )

        points = [point for _, point in points]

        if not points:
            return replace(trip, fechora_ini_viaje=inicio), []

        start = max(inicio, window.start)
        end = max(start, min(datetime.fromisoformat(points[-1].datetime), window.end))

        logger.info("[OK] luca -> %d puntos GPS del despacho %s %s.", len(points), trip.placa, f"{inicio:%Y-%m-%d %H:%M:%S}")

        return replace(trip, fechora_ini_viaje=inicio, date_range=DateRange(start=start, end=end)), points

    def get_objects(self) -> dict[str, Vehicle]:
        """
        Obtiene los IMEI de todos los vehículos de la empresa configurada.
        Retorna un diccionario indexado por placa.
        """

        response = self._post(
            "/reportes/obtener_imeis_vehiculos",
            json={"empresa": self._empresa},
        )

        response.raise_for_status()

        imeis = response.json().get("imeis", {})

        objects = {
            plate: Vehicle(
                plate=plate,
                object_id=plate,
                imei=str(imei or ""),
                credential="luca",
            )
            for plate, imei in imeis.items()
        }

        logger.info("[OK] luca -> %d vehículos encontrados.", len(objects))

        return objects

    def fetch_track(self, object_id: str, date_range: DateRange) -> list[TrackPoint]:
        """
        Puntos GPS de una placa (object_id = placa en LUCA) dentro del rango,
        combinando uno o más días (LUCA reporta por día calendario), con
        datetime en hora local de Lima.
        """

        start = to_local(date_range.start)
        end = to_local(date_range.end)

        points: list[tuple[int, TrackPoint]] = []
        incompletos: list[str] = []

        for fecha in _local_dates_between(start, end):

            puntos_dia = self._puntos_dia(object_id, fecha)

            if _sospechoso(puntos_dia):
                self._marcar_incompleto(("gps", object_id, fecha))
                incompletos.append(f"{fecha}: {len(puntos_dia)} puntos")

            for punto in puntos_dia:

                ts_ms = punto["timestamp_ms"]
                instante = _instante(ts_ms)

                if not (start <= instante <= end):
                    continue

                points.append(
                    (ts_ms, _track_point(instante, punto.get("latitude"), punto.get("longitude"), punto.get("speed")))
                )

        if incompletos:
            raise TrackIncompleto(f"LUCA devolvió pocos puntos para {object_id} ({', '.join(incompletos)})")

        points.sort(key=lambda pair: pair[0])

        logger.info("[OK] luca -> %d puntos GPS obtenidos para %s.", len(points), object_id)

        return [point for _, point in points]

    def get_dispatch_records(self, fecha_inicio: str, fecha_fin: str) -> list[dict[str, Any]]:
        """
        Obtiene el listado de despachos (placa, hora, conductor, sentido, hora
        real/calculada de fin) de la empresa/ruta configurada entre dos fechas.
        """

        response = self._post(
            "/reportes/generar_reporte_despachos",
            json={
                "empresa": self._empresa,
                "ruta": self._ruta,
                "fecha_inicio": fecha_inicio,
                "fecha_fin": fecha_fin,
            },
        )

        response.raise_for_status()

        despachos = response.json().get("despachos", [])

        logger.info("[OK] luca -> %d despachos obtenidos.", len(despachos))

        return despachos
