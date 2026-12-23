"""Resuelve un lote de viajes contra un proveedor GPS y los escribe en un sink.

Es el único bucle de la aplicación: todas las fuentes (despachos de LUCA,
listado con rango fijo, reconsideración, ...) entregan viajes y todas las
salidas (Excel ATU, un CSV por viaje, ...) los reciben por aquí.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path

import pandas as pd
from alive_progress import alive_bar

from domain.models import TrackPoint, Trip, TripOutcome, TripStatus
from domain.ports import TrackIncompleto, TrackProvider, TripSink
from domain.rules import kilometraje, lecturas_odometro, odometro_retrocede

logger = logging.getLogger(__name__)

DATE_FMT = "%Y-%m-%d %H:%M:%S"

REPORT_COLUMNS = ["REF", "PLACA", "INICIO", "FIN", "ESTADO", "PUNTOS", "KM", "KM_GPS", "ARCHIVO", "DETALLE"]

# Se añaden antes de KM cuando se pide el odómetro.
ODOMETER_COLUMNS = ["ODOMETRO_INICIAL_KM", "ODOMETRO_FINAL_KM"]

_FAILED = {TripStatus.ERROR, TripStatus.INCOMPLETO, TripStatus.SIN_OBJECT_ID, TripStatus.FILA_INVALIDA}


@dataclass
class RunReport:
    outcomes: list[TripOutcome] = field(default_factory=list)
    # Incluir ODOMETER_COLUMNS en el reporte.
    odometro: bool = False

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def processed(self) -> int:
        """Viajes consultados sin error (con o sin puntos)."""
        return sum(o.status in (TripStatus.OK, TripStatus.SIN_PUNTOS) for o in self.outcomes)

    @property
    def errors(self) -> int:
        return sum(o.status in _FAILED for o in self.outcomes)

    @property
    def track_points(self) -> int:
        return sum(o.points for o in self.outcomes)

    def counts(self) -> dict[str, int]:
        return dict(Counter(str(o.status) for o in self.outcomes))

    def to_dataframe(self) -> pd.DataFrame:

        rows = []

        for o in self.outcomes:
            date_range = o.trip.date_range if o.trip else None
            rows.append(
                {
                    "REF": o.ref,
                    "PLACA": o.placa,
                    "INICIO": date_range.start.strftime(DATE_FMT) if date_range else "",
                    "FIN": date_range.end.strftime(DATE_FMT) if date_range else "",
                    "ESTADO": str(o.status),
                    "PUNTOS": o.points,
                    "ODOMETRO_INICIAL_KM": o.odometer_start_km,
                    "ODOMETRO_FINAL_KM": o.odometer_end_km,
                    "KM": o.km,
                    "KM_GPS": o.km_gps,
                    "ARCHIVO": o.output,
                    "DETALLE": o.detail,
                }
            )

        columns = list(REPORT_COLUMNS)

        if self.odometro:
            columns[columns.index("KM"):columns.index("KM")] = ODOMETER_COLUMNS

        df = pd.DataFrame(rows, columns=columns)

        # Orden de la fuente: por REF numérico cuando lo es (N° 1, 2, ..., 10).
        orden = pd.to_numeric(df["REF"], errors="coerce")

        return df.assign(_o=orden).sort_values(["_o", "REF"], kind="stable").drop(columns="_o")

    def write_csv(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.to_dataframe().to_csv(path, index=False, encoding="utf-8-sig")
        return path

    def log_summary(self) -> None:
        logger.info(
            "RESUMEN | total=%d procesados=%d errores=%d track_points=%d estados=%s",
            self.total, self.processed, self.errors, self.track_points, self.counts(),
        )


def report_path(output_file: str | Path) -> Path:
    """<salida>_resumen.csv al lado del archivo de salida."""
    output_file = Path(output_file)
    return output_file.with_name(f"{output_file.stem}_resumen.csv")


def _attach_vehicle(trip: Trip, vehicles: dict) -> Trip | None:
    """
    Completa object_id (y el IMEI si la fila no trae uno) desde el catálogo
    del proveedor. None si la placa no está.
    """

    if trip.object_id:
        return trip

    vehicle = vehicles.get(str(trip.placa).strip())

    if vehicle is None:
        return None

    return replace(trip, object_id=vehicle.object_id, imei=trip.imei or vehicle.imei or None)


Fetch = Callable[[Trip], tuple[Trip, list[TrackPoint]]]


def _resolve(trip: Trip, fetch: Callable[[], tuple[Trip, list[TrackPoint]]], sink: TripSink) -> TripOutcome:

    try:
        resolved, points = fetch()

        if not points:
            return TripOutcome.of(resolved, TripStatus.SIN_PUNTOS)

        odometro = lecturas_odometro(points)

        return TripOutcome.of(
            resolved,
            TripStatus.OK,
            points=len(points),
            km=kilometraje(odometro),
            km_gps=kilometraje(lecturas_odometro(points, lambda p: p.gps_odometer_km)),
            odometer_start_km=odometro[0] if odometro else None,
            odometer_end_km=odometro[-1] if odometro else None,
            detail="El odómetro retrocede durante el viaje: KM no calculable" if odometro_retrocede(odometro) else "",
            output=sink.write(resolved, points),
        )

    except TrackIncompleto as ex:
        logger.warning("[INCOMPLETO] %s (%s) -> %s", trip.placa, trip.ref, ex)
        return TripOutcome.of(trip, TripStatus.INCOMPLETO, detail=str(ex))

    except Exception as ex:
        logger.error("[ERROR] %s (%s) -> %s", trip.placa, trip.ref, ex)
        return TripOutcome.of(trip, TripStatus.ERROR, detail=str(ex))


def run_trips(
    items: Iterable[Trip | TripOutcome],
    provider: TrackProvider,
    sink: TripSink,
    *,
    workers: int = 8,
    title: str = "Procesando viajes",
    fetch: Fetch | None = None,
) -> RunReport:
    """
    items: viajes a resolver; un TripOutcome en la lista (p. ej. una fila
    inválida de la fuente) pasa directo al reporte.

    fetch: cómo obtener los puntos de un viaje; devuelve el viaje (que puede
    venir corregido por el proveedor) y sus puntos. Por defecto,
    provider.fetch_track sobre el rango del viaje.

    Las consultas al proveedor corren en paralelo; la escritura en el sink
    se hace siempre desde este hilo, en el orden en que terminan. Los viajes
    con TrackIncompleto no se escriben: se vuelven a pedir de a uno al final
    y, si siguen incompletos, quedan como INCOMPLETO sin archivo.
    """

    items = list(items)

    fetch = fetch or (lambda t: (t, provider.fetch_track(t.object_id, t.date_range)))

    report = RunReport()

    vehicles = provider.get_objects()

    pending: list[Trip] = []

    for item in items:

        if isinstance(item, TripOutcome):
            report.outcomes.append(item)
            continue

        previous = sink.existing(item)

        if previous:
            report.outcomes.append(TripOutcome.of(item, TripStatus.EXISTENTE, output=previous))
            continue

        trip = _attach_vehicle(item, vehicles)

        if trip is None:
            logger.warning("[SIN_OBJECT_ID] %s no está en el catálogo del proveedor.", item.placa)
            report.outcomes.append(
                TripOutcome.of(item, TripStatus.SIN_OBJECT_ID, detail="Placa no encontrada en el proveedor GPS")
            )
            continue

        pending.append(trip)

    pending.sort(key=lambda t: (t.object_id, t.date_range.start))

    deferred: list[Trip] = []

    with alive_bar(len(items), title=title) as bar:

        for _ in range(len(items) - len(pending)):
            bar()

        with ThreadPoolExecutor(max_workers=workers) as pool:

            futures = {
                pool.submit(fetch, trip): trip
                for trip in pending
            }

            for future in as_completed(futures):

                trip = futures[future]

                bar.text(f"-> {trip.placa}")

                outcome = _resolve(trip, future.result, sink)

                if outcome.status == TripStatus.INCOMPLETO:
                    deferred.append(trip)
                    continue

                report.outcomes.append(outcome)

                bar()

        if deferred:

            logger.info("[REINTENTO] %d viajes con datos incompletos, se vuelven a pedir de a uno.", len(deferred))

            provider.descartar_incompletos()

            for trip in deferred:

                bar.text(f"reintento -> {trip.placa}")

                outcome = _resolve(trip, lambda: fetch(trip), sink)

                report.outcomes.append(outcome)

                bar()

            pendientes = [o for o in report.outcomes if o.status == TripStatus.INCOMPLETO]

            if pendientes:
                logger.warning(
                    "[INCOMPLETO] siguen incompletos tras reintentar (sin archivo, se reprocesan en la próxima corrida): %s",
                    ", ".join(f"{o.placa} ({o.ref})" for o in pendientes),
                )

    report.log_summary()

    return report
