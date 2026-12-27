from __future__ import annotations

from .alaro import AlaroProvider
from .ecmwf import EcmwfProvider
from .irm import IrmAwsProvider
from .meteo_france import MeteoFranceArchive, MeteoFranceObs
from .openmeteo import OpenMeteoForecast, OpenMeteoPast

FORECAST = {"ecmwf": EcmwfProvider, "openmeteo": OpenMeteoForecast, "alaro": AlaroProvider}
OBSERVATION = {"irm_aws": IrmAwsProvider, "meteofrance_obs": MeteoFranceObs,
               "meteofrance_archive": MeteoFranceArchive, "openmeteo_past": OpenMeteoPast}
