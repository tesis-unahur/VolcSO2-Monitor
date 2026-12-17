"""
Módulo ETL para descarga de datos de viento desde ERA5 (CDS API).

ERA5 (ECMWF): resolución espacial de 0,25° y resolución temporal horaria.
Se pide un archivo NetCDF por fecha y hora de sobrepaso, y se guarda en caché
local (data/) para no repetir descargas.

Fuentes (ver ERA5_FUENTE en config/settings.py):
- ARCO-ERA5 (Google Cloud, público): se lee directamente el punto pedido,
  sin cola de espera.
- Copernicus CDS (cdsapi): fuente original; los pedidos esperan en una cola
  compartida que puede tardar horas.
Ambas sirven el mismo reanálisis ERA5 y producen el mismo archivo NetCDF.

El nivel de viento se selecciona según el método SO2FC (Carbajal et al.),
a partir del azimut de la pluma detectado en la imagen.
"""
import numpy as np
import xarray as xr
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List, Tuple
import logging
import math
import os
import time

from config.settings import SO2FC_VENTANA_ALTURA_M  # noqa: F401
from config.settings import (
    WIND_DIR, PRESSURE_TO_HEIGHT, ERA5_TIMEOUT_COLA_S,
    ERA5_FUENTE, ARCO_ERA5_URL,
    DEFAULT_ALTITUDE_M
)
from database import get_session, DatosViento, Volcan

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ALTURAS_DISPONIBLES = sorted(PRESSURE_TO_HEIGHT.values())

ERA5_PRESSURE_LEVELS = [
    '1000', '975', '950', '925', '900', '850', '800', '750',
    '700', '650', '600', '550', '500', '450', '400', '350',
    '300', '250', '200'
]

# Dataset ARCO-ERA5 abierto una sola vez por proceso (abrirlo tarda ~10 s)
_arco_ds = None


def _abrir_arco():
    global _arco_ds
    if _arco_ds is None:
        _arco_ds = xr.open_zarr(
            ARCO_ERA5_URL, chunks=None, storage_options={'token': 'anon'}
        )[['u_component_of_wind', 'v_component_of_wind']]
    return _arco_ds


class ERA5Downloader:
    """Descargador de datos de viento ERA5 vía CDS API."""
    
    def __init__(self):
        self.wind_dir = Path(WIND_DIR)
        self.wind_dir.mkdir(parents=True, exist_ok=True)
        logger.info("ERA5Downloader inicializado")
    
    def _calcular_direccion_viento_matlab(self, u: float, v: float) -> Tuple[float, float]:
        """
        Calcula velocidad y dirección del viento EXACTAMENTE como en MATLAB.
        wdir = atan2d(vi, ui); if wdir < 0 & wdir > -180: wdir = wdir + 360
        """
        velocidad = math.sqrt(u**2 + v**2)
        wdir = math.degrees(math.atan2(v, u))
        if wdir < 0 and wdir > -180:
            wdir = wdir + 360
        return velocidad, wdir
    
    def _convertir_azimut_a_matematico(self, azimut: float) -> float:
        """
        Convierte azimut geográfico a dirección matemática.
        EXACTO como MATLAB (líneas 521-525).
        """
        if azimut > 0 and azimut < 90:
            return (azimut - 90) * -1
        else:
            return (azimut - 450) * -1
    
    def _obtener_alturas_validas(self, altura_volcan: float) -> List[int]:
        """Niveles dentro de la ventana vertical de la pluma.

        Parte del criterio del MATLAB (alturas > hvolcan) y agrega un tope
        en altura_volcan + SO2FC_VENTANA_ALTURA_M, para no seleccionar
        vientos de la alta troposfera que no transportan la pluma.
        """
        tope = altura_volcan + SO2FC_VENTANA_ALTURA_M
        return [h for h in ALTURAS_DISPONIBLES if altura_volcan < h <= tope]
    
    def _esperar_pedido(self, pedido, timeout_s: int, intervalo_s: int = 10) -> None:
        """Espera a que el pedido ERA5 esté listo, con un tope de tiempo.

        Si se supera timeout_s se cancela el pedido en CDS (para no dejarlo
        ocupando la cola) y se lanza TimeoutError.
        """
        inicio = time.monotonic()
        estado_previo = None
        while not pedido.results_ready:  # lanza excepción si CDS lo rechaza
            estado = pedido.status
            if estado != estado_previo:
                logger.info(f"Pedido ERA5 en estado '{estado}'")
                estado_previo = estado
            if time.monotonic() - inicio > timeout_s:
                try:
                    pedido.delete()
                except Exception as e:
                    logger.warning(f"No se pudo cancelar el pedido ERA5: {e}")
                raise TimeoutError(
                    f"ERA5 no respondió en {timeout_s // 60} min (pedido en estado "
                    f"'{estado}'); la imagen queda pendiente para reintentar"
                )
            time.sleep(intervalo_s)

    def _descargar_arco(self, lat: float, lon: float, fecha: datetime,
                        hora: str, destino: Path) -> None:
        """Extrae u y v de ARCO-ERA5 y los guarda con el formato del NetCDF de CDS.

        Se toma la misma caja que se pide a CDS (±0,5°, 5x5 puntos de 0,25°),
        los mismos niveles de presión y los mismos nombres de variables y
        coordenadas, para que el resto del cálculo no dependa de la fuente.
        """
        ds = _abrir_arco()
        instante = np.datetime64(f"{fecha.strftime('%Y-%m-%d')}T{hora}")
        disponible_hasta = ds.attrs.get('valid_time_stop_era5t') or ds.attrs.get('valid_time_stop')
        if disponible_hasta and instante >= np.datetime64(disponible_hasta) + np.timedelta64(1, 'D'):
            raise ValueError(f"ARCO-ERA5 tiene datos hasta {disponible_hasta}")

        # Índices de la caja; la longitud de ARCO va de 0 a 360 y se recorre
        # con módulo para cubrir volcanes cerca del meridiano 0.
        lats = ds.latitude.values
        lons = ds.longitude.values
        i_lat = int(np.abs(lats - lat).argmin())
        i_lon = int(np.abs(lons - (lon % 360)).argmin())
        idx_lat = [i for i in range(i_lat - 2, i_lat + 3) if 0 <= i < len(lats)]
        idx_lon = [i % len(lons) for i in range(i_lon - 2, i_lon + 3)]
        niveles = [int(n) for n in ERA5_PRESSURE_LEVELS]

        sub = (ds.sel(time=instante, level=niveles)
                 .isel(latitude=idx_lat, longitude=idx_lon)
                 .load())
        if bool(sub['u_component_of_wind'].isnull().all()):
            raise ValueError(f"ARCO-ERA5 no tiene datos para {instante}")

        lon_180 = ((sub.longitude.values + 180) % 360) - 180
        salida = xr.Dataset(
            {
                'u': (('pressure_level', 'latitude', 'longitude'),
                      sub['u_component_of_wind'].values.astype('float32')),
                'v': (('pressure_level', 'latitude', 'longitude'),
                      sub['v_component_of_wind'].values.astype('float32')),
            },
            coords={
                'pressure_level': np.array(niveles, dtype='float64'),
                'latitude': sub.latitude.values,
                'longitude': lon_180,
                'valid_time': instante,
            },
            attrs={'source': f"ARCO-ERA5 ({ARCO_ERA5_URL})"},
        )
        tmp = destino.with_suffix('.nc.part')
        salida.to_netcdf(tmp)
        tmp.replace(destino)

    def _descargar_cds(self, lat: float, lon: float, fecha: datetime,
                       hora: str, destino: Path) -> None:
        """Pide u y v a Copernicus CDS y guarda el NetCDF en destino."""
        import cdsapi

        margen = 0.5
        area = [lat + margen, lon - margen, lat - margen, lon + margen]
        # Limites de reintento: por defecto el cliente reintenta
        # 500 veces cada 120 s (mas de 16 horas) ante un fallo de red,
        # lo que bloquea el procesamiento en lote.
        c = cdsapi.Client(timeout=120, retry_max=3, sleep_max=30,
                          wait_until_complete=False)
        pedido = c.retrieve('reanalysis-era5-pressure-levels', {
            'product_type': 'reanalysis',
            'variable': ['u_component_of_wind', 'v_component_of_wind'],
            'pressure_level': ERA5_PRESSURE_LEVELS,
            'year': str(fecha.year),
            'month': f"{fecha.month:02d}",
            'day': f"{fecha.day:02d}",
            'time': hora,
            'area': area,
            'format': 'netcdf'
        })
        self._esperar_pedido(pedido, ERA5_TIMEOUT_COLA_S)
        # Se descarga a un temporal y se renombra al final, para no
        # dejar en caché un archivo a medio escribir.
        tmp = destino.with_suffix('.nc.part')
        pedido.download(str(tmp))
        tmp.replace(destino)

    def _hora_mas_cercana(self, fecha: datetime) -> str:
        hora = fecha.hour
        if fecha.minute >= 30:
            hora = min(hora + 1, 23)
        return f"{hora:02d}:00"
    
    def descargar_viento_era5(
        self, lat: float, lon: float, fecha: datetime,
        altura_volcan: float = DEFAULT_ALTITUDE_M
    ) -> Optional[Dict]:
        """Descarga datos de viento de ERA5 para una ubicación y fecha."""
        try:
            hora = self._hora_mas_cercana(fecha)
            logger.info(f"Descargando vientos ERA5 para {fecha.strftime('%Y-%m-%d')} {hora}")
            
            # La caché incluye la ubicación: el archivo cubre solo ±0,5°
            # alrededor del volcán, y sin ella dos volcanes con imágenes de la
            # misma fecha y hora compartirían (mal) el mismo viento.
            fname = self.wind_dir / (
                f"era5_{lat:.2f}_{lon:.2f}_{fecha.strftime('%Y%m%d')}_{hora.replace(':','')}.nc"
            )
            
            if not fname.exists():
                descargado = False
                if ERA5_FUENTE == 'arco':
                    try:
                        self._descargar_arco(lat, lon, fecha, hora, fname)
                        descargado = True
                        logger.info(f"Viento ERA5 obtenido de ARCO-ERA5: {fname}")
                    except Exception as e:
                        logger.warning(f"ARCO-ERA5 no disponible ({e}); se usa Copernicus CDS")
                if not descargado:
                    self._descargar_cds(lat, lon, fecha, hora, fname)
                    logger.info(f"Archivo ERA5 descargado de CDS: {fname}")
            else:
                logger.info(f"Usando cache ERA5: {fname}")
            
            ds = xr.open_dataset(fname)
            u_data = ds['u'].sel(latitude=lat, longitude=lon, method='nearest').squeeze()
            v_data = ds['v'].sel(latitude=lat, longitude=lon, method='nearest').squeeze()
            
            levels_disponibles = ds.pressure_level.values
            logger.info(f"Niveles disponibles en ERA5: {list(levels_disponibles.astype(int))}")
            
            datos_viento = []
            alturas_validas = self._obtener_alturas_validas(altura_volcan)
            logger.info(f"Alturas válidas: {alturas_validas}")
            
            for level in levels_disponibles:
                level_int = int(level)
                altura = PRESSURE_TO_HEIGHT.get(level_int)
                if altura is None or altura not in alturas_validas:
                    continue
                try:
                    u = float(u_data.sel(pressure_level=level).values.item())
                    v = float(v_data.sel(pressure_level=level).values.item())
                except Exception:
                    continue
                
                velocidad, dir_matematica = self._calcular_direccion_viento_matlab(u, v)
                datos_viento.append({
                    'altura_m': altura, 'nivel_presion_hpa': level_int,
                    'u_component': u, 'v_component': v,
                    'velocidad_ms': velocidad, 'direccion_matematica': dir_matematica,
                })
            
            ds.close()
            
            if not datos_viento:
                return None
            
            datos_viento.sort(key=lambda x: x['altura_m'])
            
            logger.info(f"Vientos ERA5 obtenidos para {len(datos_viento)} alturas:")
            for v in datos_viento:
                logger.info(f"  {v['altura_m']:>5}m ({v['nivel_presion_hpa']:>4}hPa): "
                           f"{v['velocidad_ms']:>5.1f} m/s, dir_mat={v['direccion_matematica']:>6.1f}\u00b0")
            
            return {
                'fecha': fecha, 'lat': lat, 'lon': lon,
                'altura_volcan': altura_volcan,
                'vientos_por_altura': datos_viento
            }
        except TimeoutError as e:
            logger.error(str(e))
            raise RuntimeError(str(e)) from e
        except Exception as e:
            logger.error(f"Error descargando vientos ERA5: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def buscar_altura_por_azimut(
        self, datos_viento: Dict, azimut_pluma: float, tolerancia: float = 45
    ) -> Optional[Dict]:
        """Busca la altura donde la dirección del viento coincide con el azimut de la pluma."""
        if not datos_viento or 'vientos_por_altura' not in datos_viento:
            return None
        vientos = datos_viento['vientos_por_altura']
        if not vientos:
            return None
        
        plume_az_mat = self._convertir_azimut_a_matematico(azimut_pluma)
        logger.info(f"Azimut pluma: {azimut_pluma:.1f}\u00b0 geogr\u00e1fico = {plume_az_mat:.1f}\u00b0 matem\u00e1tico")
        
        mejor_match = None
        menor_diferencia = float('inf')
        
        for viento in vientos:
            dif = abs(viento['direccion_matematica'] - plume_az_mat)
            if dif > 180:
                dif = 360 - dif
            logger.info(f"  Altura {viento['altura_m']:>5}m: dir_viento={viento['direccion_matematica']:>6.1f}\u00b0, "
                       f"vel={viento['velocidad_ms']:.1f}m/s, dif={dif:.1f}\u00b0")
            if dif < menor_diferencia:
                menor_diferencia = dif
                mejor_match = viento
        
        if mejor_match:
            if menor_diferencia <= tolerancia:
                logger.info(f"\u2713 Altura seleccionada: {mejor_match['altura_m']}m (diferencia={menor_diferencia:.1f}\u00b0)")
            else:
                logger.warning(
                    f"\u2717 Ningun nivel coincide con el azimut de la pluma: "
                    f"la mejor diferencia es {menor_diferencia:.1f}\u00b0 > {tolerancia}\u00b0. "
                    f"Se descarta la imagen."
                )
                return None
            
            dir_mat = mejor_match['direccion_matematica']
            azimut_viento = 90 - dir_mat
            if azimut_viento < 0:
                azimut_viento += 360
            if azimut_viento >= 360:
                azimut_viento -= 360
            mejor_match['azimut_grados'] = azimut_viento
            return mejor_match
        
        return vientos[0] if vientos else None
    
    def guardar_datos_viento(self, volcan_id: int, datos_viento: Dict, altura_seleccionada: Dict) -> Optional[int]:
        """Guarda datos de viento en la base de datos."""
        session = get_session()
        try:
            registro = DatosViento(
                volcan_id=volcan_id, fecha_hora=datos_viento['fecha'],
                latitud=datos_viento['lat'], longitud=datos_viento['lon'],
                nivel_presion_hpa=altura_seleccionada.get('nivel_presion_hpa'),
                altitud_m=altura_seleccionada.get('altura_m'),
                u_component=altura_seleccionada.get('u_component'),
                v_component=altura_seleccionada.get('v_component'),
                velocidad_ms=altura_seleccionada.get('velocidad_ms'),
                direccion_grados=altura_seleccionada.get('azimut_grados'),
                fuente="ERA5"
            )
            session.add(registro)
            session.commit()
            registro_id = registro.id
            logger.info(f"Datos de viento ERA5 guardados con ID {registro_id}")
            return registro_id
        except Exception as e:
            logger.error(f"Error guardando datos de viento: {e}")
            session.rollback()
            return None
        finally:
            session.close()


def obtener_viento_para_imagen(
    volcan_id: int, lat: float, lon: float, fecha: datetime,
    altitud_m: float = DEFAULT_ALTITUDE_M, azimut_pluma: float = None
) -> Optional[Dict]:
    """Función principal para obtener datos de viento ERA5 para una imagen TROPOMI."""
    downloader = ERA5Downloader()
    
    datos = downloader.descargar_viento_era5(lat=lat, lon=lon, fecha=fecha, altura_volcan=altitud_m)
    if not datos:
        # Falla de descarga/lectura de ERA5 (credenciales, red, licencia):
        # distinto de "ningún nivel coincide con la pluma", que sí devuelve None.
        raise RuntimeError("No se pudo obtener el viento ERA5 (ver logs de la API)")

    if azimut_pluma is not None:
        viento_seleccionado = downloader.buscar_altura_por_azimut(datos, azimut_pluma)
    else:
        logger.warning("No se proporcion\u00f3 azimut de pluma, usando primera altura")
        viento_seleccionado = datos['vientos_por_altura'][0] if datos['vientos_por_altura'] else None
    
    if viento_seleccionado:
        downloader.guardar_datos_viento(volcan_id, datos, viento_seleccionado)
        return {
            'velocidad_ms': viento_seleccionado['velocidad_ms'],
            'direccion_grados': viento_seleccionado.get('azimut_grados', viento_seleccionado['direccion_matematica']),
            'altura_m': viento_seleccionado['altura_m'],
            'nivel_presion_hpa': viento_seleccionado['nivel_presion_hpa'],
            'u_component': viento_seleccionado['u_component'],
            'v_component': viento_seleccionado['v_component']
        }
    return None
