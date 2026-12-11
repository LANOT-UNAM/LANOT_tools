#! /usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mapdrawer - Herramienta para dibujar mapas y decoraciones en imágenes satelitales.

Permite sobreponer capas vectoriales (costas, fronteras), logos, timestamps y leyendas
sobre imágenes. Soporta proyecciones GOES y otras proyecciones vía pyproj.

Autor: Alejandro Aguilar Sierra
LANOT - Laboratorio Nacional de Observación de la Tierra
"""

import os
import csv
import sys
import argparse
import re
import json
from PIL import Image, ImageDraw, ImageFont, ImageColor
import fiona
import math
import numpy as np

from metadata import Metadata

try:
    from colorpalettetable import ColorPaletteTable
    HAS_CPT = True
except ImportError:
    HAS_CPT = False

# Desactivar límite de píxeles para imágenes satelitales grandes
Image.MAX_IMAGE_PIXELS = None

# Intentamos importar rasterio para lectura de metadatos GeoTIFF
try:
    import rasterio
    import rasterio.windows
    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False

# Intentamos importar pyproj. Si no existe, el programa sigue funcionando en modo lineal.
try:
    from pyproj import Transformer
    from pyproj.enums import TransformDirection
    HAS_PYPROJ = True
except ImportError:
    HAS_PYPROJ = False

VERBOSE = False

# Bandera interna: convertir colorbar de Kelvin a Celsius cuando el CPT/metadatos
# reporten unidades en K. No afecta el color de los pixeles, solo la leyenda.
CONVERT_KELVIN_TO_CELSIUS = True


def debug_msg(msg):
    if VERBOSE:
        print(f"[DEBUG] {msg}", file=sys.stderr)


def _crs_label(crs):
    """Versión corta de un CRS para mensajes: un WKT2 completo ocupa pantallas."""
    crs = str(crs)
    return crs if len(crs) <= 80 else crs[:77] + '...'


# --resample: un mismo nombre vale para escalar (Pillow) y para reproyectar
# (rasterio). Solo los filtros que existen en las dos bibliotecas, para que
# "nearest" signifique sin interpolar en toda la cadena. 'auto' conserva lo de
# siempre: LANCZOS al escalar, bilinear al reproyectar.
RESAMPLE_CHOICES = ('auto', 'nearest', 'bilinear', 'cubic', 'lanczos', 'average')

_PIL_RESAMPLE = {
    'nearest': Image.Resampling.NEAREST,
    'bilinear': Image.Resampling.BILINEAR,
    'cubic': Image.Resampling.BICUBIC,
    'lanczos': Image.Resampling.LANCZOS,
    'average': Image.Resampling.BOX,
}


def pil_resample(name='auto', mode=None, auto='lanczos'):
    """Filtro de Pillow para --resample. Las imágenes en modo 'P' siempre usan
    NEAREST: interpolar índices de paleta inventa colores (Pillow lo fuerza
    igual)."""
    if mode == 'P':
        return Image.Resampling.NEAREST
    if name in (None, 'auto'):
        name = auto
    return _PIL_RESAMPLE[name]


def warp_resampling(name='auto'):
    """Método de rasterio.warp para --resample; 'auto' es bilinear."""
    from rasterio.warp import Resampling
    if name in (None, 'auto'):
        name = 'bilinear'
    return getattr(Resampling, name)


def warp_pil_image(img, src_crs, src_bounds, dst_crs, resample='auto'):
    """Reproyecta una imagen PIL de src_crs a dst_crs.

    Args:
        img (PIL.Image): Imagen fuente (modo RGB o RGBA).
        src_crs (str): CRS de la imagen fuente (EPSG, Proj4 o WKT).
        src_bounds (tuple): Límites fuente (left, bottom, right, top) en unidades de src_crs.
        dst_crs (str): CRS destino (ej. 'epsg:3857').
        resample (str): Uno de RESAMPLE_CHOICES; 'auto' es bilinear.

    Returns:
        tuple: (warped_img, dst_transform, dst_w, dst_h, new_bounds)
               new_bounds es (left, bottom, right, top) en unidades de dst_crs.

    Raises:
        RuntimeError: Si rasterio no está disponible.
    """
    if not HAS_RASTERIO:
        raise RuntimeError("rasterio es necesario para reproyectar (--o_crs). "
                           "Instálalo con: pip install rasterio")

    from rasterio.transform import from_bounds as transform_from_bounds
    from rasterio.warp import calculate_default_transform, reproject, transform_bounds
    from rasterio.crs import CRS

    src_crs_obj = CRS.from_user_input(src_crs)
    dst_crs_obj = CRS.from_user_input(dst_crs)

    left, bottom, right, top = src_bounds
    src_w, src_h = img.size

    src_transform = transform_from_bounds(left, bottom, right, top, src_w, src_h)

    dst_transform, dst_w, dst_h = calculate_default_transform(
        src_crs_obj, dst_crs_obj, src_w, src_h, left=left, bottom=bottom, right=right, top=top)

    # Separar bandas RGB y reproyectar cada una.
    # Se añade una banda alpha sintética (todo 255) para que las áreas sin datos
    # queden transparentes (alpha=0) en lugar de negras.
    arr = np.array(img.convert('RGB'))  # siempre H×W×3
    n_rgb = 3
    bands_to_warp = [arr[:, :, i].astype(np.float32) for i in range(n_rgb)]
    # Banda alpha sintética: todo opaco en el origen
    bands_to_warp.append(np.full((src_h, src_w), 255, dtype=np.float32))

    warped_bands = []
    for src_band in bands_to_warp:
        dst_band = np.zeros((dst_h, dst_w), dtype=np.float32)
        reproject(
            source=src_band,
            destination=dst_band,
            src_transform=src_transform,
            src_crs=src_crs_obj,
            dst_transform=dst_transform,
            dst_crs=dst_crs_obj,
            resampling=warp_resampling(resample),
            src_nodata=None,
            dst_nodata=0,
        )
        # cubic y lanczos se pasan de 0-255 en los bordes; sin clip, astype
        # daría la vuelta (256 -> 0) y dejaría píxeles negros o transparentes.
        warped_bands.append(np.clip(dst_band, 0, 255).astype(np.uint8))

    warped_arr = np.dstack(warped_bands)  # H×W×4 (RGBA)
    warped_img = Image.fromarray(warped_arr, mode='RGBA')

    new_bounds = transform_bounds(src_crs_obj, dst_crs_obj, left, bottom, right, top)

    return warped_img, dst_transform, dst_w, dst_h, new_bounds


# Regiones predefinidas (ulx, uly, lrx, lry)
# Valores típicos para GOES-16 (East)
PREDEFINED_REGIONS = {
    'conus': (-152.1093, 56.76145, -52.94688, 14.57134),
    # Para Full Disk, definimos lat/lon aproximados, pero MapDrawer
    # usará límites en metros hardcoded si detecta esta clave y proyección GOES.
    'fulldisk': (-156.2995, 81.3282, 6.2995, -81.3282),
    'fd': (-156.2995, 81.3282, 6.2995, -81.3282),
}

# Límites en metros para Full Disk GOES-R (ABI)
# h * 0.151872 radians
GOES_FD_EXTENT_METERS = {
    'min_x': -5434894.885056,
    'max_y': 5434894.885056,
    'width': 10869789.770112,
    'height': -10869789.770112  # Negativo porque y_min - y_max
}

# Límites en metros para CONUS GOES-16 (East)
# x_rad: [-0.101360, 0.038640], y_rad: [0.128240, 0.044240]
# h = 35786023.0
GOES_CONUS_EXTENT_METERS = {
    'min_x': -3627271.29,
    'max_y': 4589200.59,
    'width': 5010043.22,
    'height': -3006025.93
}

# Directorio global de recursos (instalación estándar). LANOT_DIR lo
# sustituye, p.ej. para probar un gpkg o un logo sin tocar lo instalado.
GLOBAL_LANOT_DIR = os.environ.get("LANOT_DIR") or "/usr/local/share/lanot"


class LazyGeoTIFF:
    """GeoTIFF con tamaño conocido y píxeles sin leer, para --clip.

    MapDrawer.crop() solo necesita width/height para pasar el recorte a
    píxeles; aquí crop() lee de disco solo esa ventana. En un disco completo
    de hpsv (8978×8973, tiles de 512) son ~0.05 s contra ~2.3 s de leerlo
    entero con PIL para tirar casi todo. Los píxeles son los de
    Image.open(path).convert('RGB'), por eso open() solo acepta lo que PIL
    lee como muestras crudas: uint8 gris o RGB(A), sin paleta. El modo se
    toma de la cabecera que lee PIL, no de rasterio: hpsv escribe
    PhotometricInterpretation=RGB y GDAL aun así reporta las bandas como
    'undefined'.
    """

    # (modo de PIL, PhotometricInterpretation, ExtraSamples) aceptados:
    # gris con 0=negro, RGB, y RGBA con alfa no premultiplicado.
    _ACCEPTED = {('L', 1, None), ('RGB', 2, None), ('RGBA', 2, 2), ('RGBA', 2, (2,))}

    def __init__(self, path, width, height, mode):
        self.path = path
        self.width = width
        self.height = height
        self.mode = mode

    @property
    def size(self):
        return (self.width, self.height)

    @classmethod
    def open(cls, path):
        """LazyGeoTIFF de path, o None si hay que leerlo con PIL."""
        if not HAS_RASTERIO:
            return None
        try:
            with Image.open(path) as im:  # solo la cabecera
                tags = getattr(im, 'tag_v2', {})
                key = (im.mode, tags.get(262), tags.get(338))
                if key not in cls._ACCEPTED:
                    debug_msg(f"LazyGeoTIFF: {key} no aceptado; se lee completo")
                    return None
                mode, size = im.mode, im.size
            with rasterio.open(path) as src:
                if (src.count != len(mode) or set(src.dtypes) != {'uint8'}
                        or (src.width, src.height) != size):
                    return None
                return cls(path, src.width, src.height, mode)
        except Exception as e:
            debug_msg(f"LazyGeoTIFF: se lee completo con PIL ({e})")
            return None

    def crop(self, box):
        left, upper, right, lower = box
        window = rasterio.windows.Window(left, upper, right - left, lower - upper)
        with rasterio.open(self.path) as src:
            arr = src.read(window=window)
        debug_msg(f"LazyGeoTIFF: ventana {box} de {self.size}")
        if self.mode == 'L':
            img = Image.fromarray(arr[0], 'L')
        else:
            img = Image.fromarray(np.moveaxis(arr, 0, -1), self.mode)
        return img.convert('RGB')

    def load(self):
        return self.crop((0, 0, self.width, self.height))


def resolve_cpt_path(cpt_path):
    """Resuelve un CPT relativo contra el directorio global de paletas.

    Devuelve la ruta tal cual si existe; si no, busca el mismo nombre de
    archivo en <GLOBAL_LANOT_DIR>/colortables.
    """
    if not cpt_path or os.path.exists(cpt_path):
        return cpt_path
    global_path = os.path.join(GLOBAL_LANOT_DIR, "colortables",
                               os.path.basename(cpt_path))
    return global_path if os.path.exists(global_path) else cpt_path


class MapDrawer:
    def __init__(self, lanot_dir=GLOBAL_LANOT_DIR, target_crs=None):
        """
        Inicializa el dibujante de mapas.

        Args:
            lanot_dir (str): Ruta base de los recursos (shapefiles/logos).
            target_crs (str, opcional): Código EPSG (ej. 'epsg:3857'), string Proj4 o WKT, 
                                        Si es None, usa proyección lineal (Plate Carrée).
        """
        self.lanot_dir = lanot_dir
        self.image = None
        self._shp_cache = {}  # Caché para no re-leer shapefiles del disco
        # Mapeo interno de capas simbólicas -> rutas relativas de archivos vectoriales
        # Se puede extender con add_layer(). Las claves se manejan en mayúsculas.
        # Soporta GeoPackage (.gpkg) y Shapefiles (.shp)
        self._layers = {
            'COASTLINE': 'gpkg/costas_mundo_10m.gpkg',
            'COUNTRIES': 'gpkg/paises_fronteras_10m.gpkg',
            'MEXSTATES': 'gpkg/mexico_estados.gpkg'
            # Alternativa con más detalle: 'shapefiles/dest_2015gwLines.shp'
        }

        # Configuración de proyección
        self.use_proj = False
        self.transformer = None

        if target_crs:
            debug_msg(f"MapDrawer init con target_crs='{target_crs}'")
            if HAS_PYPROJ:
                # 'always_xy=True' asegura el orden (lon, lat)
                self.transformer = Transformer.from_crs(
                    "epsg:4326", target_crs, always_xy=True)
                self.use_proj = True
                print(f"Info: Usando proyección {_crs_label(target_crs)} vía pyproj.")
            else:
                print(
                    "Advertencia: pyproj no está instalado. Se usará proyección lineal simple.")

        # Coordenadas (se inicializan en 0)
        self.bounds = {'ulx': 0., 'uly': 0., 'lrx': 0., 'lry': 0.}

    def _load_font(self, size):
        """Carga una fuente TrueType del sistema con el tamaño especificado.
        
        Args:
            size (int): Tamaño de la fuente en puntos.
            
        Returns:
            ImageFont: Fuente cargada o fuente por defecto si falla.
        """
        font_paths = [
            '/usr/share/fonts/truetype/jetbrains-mono/JetBrainsMono-Regular.ttf',
            '/usr/share/fonts/jetbrains-mono-fonts/JetBrainsMono-Regular.ttf',
            '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf',
            '/usr/share/fonts/dejavu-sans-mono-fonts/DejaVuSansMono.ttf',
        ]
        for font_path in font_paths:
            try:
                return ImageFont.truetype(font_path, size)
            except (OSError, IOError, RuntimeError):
                continue
        
        # Fallback
        try:
            return ImageFont.truetype("DejaVuSans.ttf", size)
        except IOError:
            return ImageFont.load_default()

    def set_image(self, pil_image):
        self.image = pil_image

    def set_bounds(self, ulx, uly, lrx, lry):
        """
        Define los límites geográficos (Lon/Lat WGS84) de la imagen.
        Si se usa pyproj, calcula también los límites en el plano proyectado.
        """
        debug_msg(f"set_bounds: ulx={ulx}, uly={uly}, lrx={lrx}, lry={lry}")
        self.bounds['ulx'] = ulx
        self.bounds['uly'] = uly
        self.bounds['lrx'] = lrx
        self.bounds['lry'] = lry

        if self.use_proj:
            # Para proyecciones curvas (como GOES), muestrear el perímetro
            # para obtener los límites correctos en el espacio proyectado
            n_samples = 50
            edge_lon = []
            edge_lat = []

            # Borde superior e inferior
            lon_samples = np.linspace(ulx, lrx, n_samples)
            edge_lon.extend(lon_samples)
            edge_lat.extend([uly] * n_samples)
            edge_lon.extend(lon_samples)
            edge_lat.extend([lry] * n_samples)

            # Borde izquierdo y derecho
            lat_samples = np.linspace(lry, uly, n_samples)
            edge_lon.extend([ulx] * n_samples)
            edge_lat.extend(lat_samples)
            edge_lon.extend([lrx] * n_samples)
            edge_lat.extend(lat_samples)

            # Transformar todos los puntos del perímetro
            x_vals, y_vals = self.transformer.transform(edge_lon, edge_lat)

            # Filtrar valores inválidos
            x_vals = np.array(x_vals)
            y_vals = np.array(y_vals)
            valid_mask = np.isfinite(x_vals) & np.isfinite(y_vals)

            if np.any(valid_mask):
                x_valid = x_vals[valid_mask]
                y_valid = y_vals[valid_mask]

                x_min = np.min(x_valid)
                x_max = np.max(x_valid)
                y_min = np.min(y_valid)
                y_max = np.max(y_valid)
            else:
                # Fallback: usar solo las esquinas
                x_min, y_max = self.transformer.transform(ulx, uly)
                x_max, y_min = self.transformer.transform(lrx, lry)

            self.proj_bounds = {
                'min_x': x_min, 'max_y': y_max,
                'width': x_max - x_min,
                'height': y_min - y_max  # Note: y_min suele ser menor que y_max
            }
            debug_msg(f"Límites proyectados calculados: {self.proj_bounds}")

    def set_projected_bounds(self, min_x, min_y, max_x, max_y):
        """
        Define los límites en coordenadas proyectadas (metros, etc).
        Calcula inversamente los límites Lat/Lon para optimización de clipping.
        """
        self.proj_bounds = {
            'min_x': min_x,
            'max_y': max_y,
            'width': max_x - min_x,
            'height': min_y - max_y  # Negativo si max_y > min_y
        }
        debug_msg(
            f"Límites proyectados establecidos directamente: {self.proj_bounds}")

        if self.use_proj and self.transformer:
            try:
                # Calcular bounds lat/lon aproximados para el clipping
                # Usar esquinas y centro
                xs = [min_x, max_x, max_x, min_x, (min_x+max_x)/2]
                ys = [min_y, min_y, max_y, max_y, (min_y+max_y)/2]

                lons, lats = self.transformer.transform(
                    xs, ys, direction=TransformDirection.INVERSE)

                # Filtrar valores finitos
                valid_lons = [l for l in lons if math.isfinite(l)]
                valid_lats = [l for l in lats if math.isfinite(l)]

                if valid_lons and valid_lats:
                    ulx, lrx = min(valid_lons), max(valid_lons)
                    lry, uly = min(valid_lats), max(valid_lats)

                    # Si los límites colapsan (ej. solo el centro es válido en Full Disk),
                    # usar fallback global.
                    if (lrx - ulx) < 1e-5 and (uly - lry) < 1e-5:
                        debug_msg(
                            "Límites estimados colapsados (posible Full Disk). Usando fallback global.")
                        self.bounds = {'ulx': -180,
                                       'uly': 90, 'lrx': 180, 'lry': -90}
                    else:
                        self.bounds['ulx'] = ulx
                        self.bounds['lrx'] = lrx
                        self.bounds['lry'] = lry
                        self.bounds['uly'] = uly
                    debug_msg(f"Límites Lat/Lon estimados: {self.bounds}")
                else:
                    # Fallback si no hay puntos válidos
                    self.bounds = {'ulx': -180,
                                   'uly': 90, 'lrx': 180, 'lry': -90}
            except Exception as e:
                debug_msg(
                    f"Advertencia: No se pudieron calcular límites Lat/Lon inversos: {e}")
                # Fallback a todo el mundo
                self.bounds = {'ulx': -180, 'uly': 90, 'lrx': 180, 'lry': -90}

    def output_grid(self):
        """
        Límites (left, bottom, right, top) de la imagen actual en el CRS de
        destino: la rejilla con la que se dibujaron las capas, ya recortada.
        None si no hay proyección (modo lineal) o no se fijaron límites.
        """
        pb = getattr(self, 'proj_bounds', None)
        if not self.use_proj or not pb or not pb['width'] or not pb['height']:
            return None
        left, top = pb['min_x'], pb['max_y']
        right, bottom = left + pb['width'], top + pb['height']
        return (min(left, right), min(bottom, top),
                max(left, right), max(bottom, top))

    def get_region_bounds(self, recorte_name, csv_path=None):
        """Obtiene los límites (ulx, uly, lrx, lry) de una región por nombre."""
        name_lower = recorte_name.lower()

        if name_lower in PREDEFINED_REGIONS:
            return PREDEFINED_REGIONS[name_lower]

        if csv_path is None:
            csv_path = os.path.join(
                self.lanot_dir, "docs/recortes_coordenadas.csv")

        try:
            if os.path.exists(csv_path):
                with open(csv_path, newline='') as csvfile:
                    reader = csv.reader(csvfile)
                    for row in reader:
                        if row[0] == recorte_name:
                            return [float(i) for i in row[2:]]
        except Exception:
            pass
        return None

    def load_bounds_from_csv(self, recorte_name, csv_path=None):
        vals = self.get_region_bounds(recorte_name, csv_path)

        if not vals:
            print(f"Advertencia: Recorte '{recorte_name}' no encontrado.")
            return False

        name_lower = recorte_name.lower()

        # Verificar casos especiales de proyección (GOES FD/CONUS)
        if self.use_proj:
            if name_lower in ('fd', 'fulldisk'):
                self.proj_bounds = GOES_FD_EXTENT_METERS.copy()
                self.bounds['ulx'], self.bounds['uly'], self.bounds['lrx'], self.bounds['lry'] = vals
                print(
                    f"Info: Usando límites Full Disk GOES en metros: {self.proj_bounds}")
                return True

            if name_lower == 'conus':
                self.proj_bounds = GOES_CONUS_EXTENT_METERS.copy()
                self.bounds['ulx'], self.bounds['uly'], self.bounds['lrx'], self.bounds['lry'] = vals
                print(
                    f"Info: Usando límites CONUS GOES en metros: {self.proj_bounds}")
                return True

        self.set_bounds(*vals)
        print(f"Info: Usando región '{recorte_name}': {vals}")
        return True

    def _geo2pixel(self, lon, lat):
        """Convierte lon/lat a u/v (píxeles) usando la estrategia activa.
           Devuelve None si la proyección falla (infinito/nan).
        """
        w = self.image.width
        h = self.image.height

        if self.use_proj:
            # 1. Proyectar punto (Lat/Lon -> Metros)
            x_p, y_p = self.transformer.transform(lon, lat)

            # Verificar si el resultado es finito
            if not (math.isfinite(x_p) and math.isfinite(y_p)):
                return None

            # 2. Interpolar en el plano proyectado
            pb = self.proj_bounds
            if pb['width'] == 0 or pb['height'] == 0:
                return 0, 0

            u = int(w * (x_p - pb['min_x']) / pb['width'])
            # Coordenada Y de imagen crece hacia abajo, coordenadas geográficas/proyectadas crecen hacia arriba
            v = int(h * (y_p - pb['max_y']) / pb['height'])
            return u, v

        else:
            # Estrategia Original (Lineal / Plate Carrée)
            b = self.bounds
            width_span = b['lrx'] - b['ulx']
            height_span = b['uly'] - b['lry']  # uly suele ser mayor que lry

            if width_span == 0 or height_span == 0:
                return 0, 0

            u = int(w * (lon - b['ulx']) / width_span)
            v = int(h * (b['uly'] - lat) / height_span)
            return u, v

    def _geo2pixel_array(self, lons, lats):
        """_geo2pixel() sobre arrays: una sola llamada a pyproj por trazo.

        Devuelve (u, v, ok), con ok=False donde _geo2pixel() devolvería None.
        Mismas operaciones en float64 y truncamiento hacia cero que int(),
        así que los píxeles coinciden con los de la versión punto por punto.
        """
        w = self.image.width
        h = self.image.height
        zeros = np.zeros(len(lons), dtype=np.int64)

        if self.use_proj:
            x_p, y_p = self.transformer.transform(lons, lats)
            x_p = np.asarray(x_p, dtype=np.float64)
            y_p = np.asarray(y_p, dtype=np.float64)
            ok = np.isfinite(x_p) & np.isfinite(y_p)
            pb = self.proj_bounds
            if pb['width'] == 0 or pb['height'] == 0:
                return zeros, zeros, ok
            with np.errstate(invalid='ignore'):
                u = np.where(ok, w * (x_p - pb['min_x']) / pb['width'], 0)
                v = np.where(ok, h * (y_p - pb['max_y']) / pb['height'], 0)
            return u.astype(np.int64), v.astype(np.int64), ok

        ok = np.ones(len(lons), dtype=bool)
        b = self.bounds
        width_span = b['lrx'] - b['ulx']
        height_span = b['uly'] - b['lry']
        if width_span == 0 or height_span == 0:
            return zeros, zeros, ok
        u = w * (lons - b['ulx']) / width_span
        v = h * (b['uly'] - lats) / height_span
        return u.astype(np.int64), v.astype(np.int64), ok

    def _draw_path(self, draw, coords, color, line_width, margin=5.0):
        """Dibuja una polilínea lon/lat, cortándola donde sale del recuadro
        (con margen) o la proyección no es finita; tramos de < 2 puntos se omiten.
        """
        if len(coords) < 2:
            return
        pts = np.asarray(coords, dtype=np.float64)[:, :2]
        lons, lats = pts[:, 0], pts[:, 1]
        b = self.bounds
        inside = ((b['ulx'] - margin < lons) & (lons < b['lrx'] + margin) &
                  (b['lry'] - margin < lats) & (lats < b['uly'] + margin))
        if inside.sum() < 2:
            return

        idx = np.flatnonzero(inside)
        u, v, ok = self._geo2pixel_array(lons[idx], lats[idx])
        valid = np.zeros(len(lons), dtype=bool)
        valid[idx[ok]] = True
        uv = np.zeros((len(lons), 2), dtype=np.int64)
        uv[idx, 0] = u
        uv[idx, 1] = v

        # Tramos consecutivos de puntos válidos
        edges = np.diff(np.concatenate(([0], valid.view(np.int8), [0])))
        starts = np.flatnonzero(edges == 1)
        ends = np.flatnonzero(edges == -1)
        for s, e in zip(starts, ends):
            if e - s >= 2:
                draw.line(uv[s:e].ravel().tolist(), fill=color, width=line_width)

    def crop(self, ulx, uly, lrx, lry):
        """Recorta la imagen a los límites geográficos especificados."""
        if self.image is None:
            return

        debug_msg(f"Calculando recorte para: {ulx}, {uly}, {lrx}, {lry}")

        # La región pedida puede rebasar los datos disponibles (p.ej. un recorte
        # definido para GOES-19 aplicado a una imagen de GOES-18). Hay que ajustarla
        # a la extensión real ANTES de pasar a píxeles: el recorte en píxeles se topa
        # con el borde de la imagen de todos modos, y si los bounds conservaran la
        # región pedida quedarían describiendo píxeles que no existen, desplazando
        # todo lo que se dibuje después.
        b = self.bounds
        if not (b['ulx'] == b['uly'] == b['lrx'] == b['lry'] == 0):
            x_lo, x_hi = sorted((b['ulx'], b['lrx']))
            y_lo, y_hi = sorted((b['lry'], b['uly']))

            clipped = (min(max(ulx, x_lo), x_hi), min(max(uly, y_lo), y_hi),
                       min(max(lrx, x_lo), x_hi), min(max(lry, y_lo), y_hi))

            if clipped != (ulx, uly, lrx, lry):
                debug_msg(f"Región fuera de los datos disponibles; ajustada a: "
                          f"{clipped[0]}, {clipped[1]}, {clipped[2]}, {clipped[3]}")
                ulx, uly, lrx, lry = clipped

        # Convertir coordenadas geográficas a píxeles
        res1 = self._geo2pixel(ulx, uly)
        res2 = self._geo2pixel(lrx, lry)

        if res1 is None or res2 is None:
            print(
                "Error: Coordenadas de recorte fuera de proyección o inválidas.", file=sys.stderr)
            return

        u1, v1 = res1
        u2, v2 = res2

        # Asegurar orden correcto (min, max)
        min_u, max_u = sorted([u1, u2])
        min_v, max_v = sorted([v1, v2])

        # Validar límites de imagen y recortar
        min_u = max(0, min_u)
        min_v = max(0, min_v)
        max_u = min(self.image.width, max_u)
        max_v = min(self.image.height, max_v)

        if max_u > min_u and max_v > min_v:
            debug_msg(
                f"Recortando imagen a píxeles: {min_u}, {min_v}, {max_u}, {max_v}")
            self.image = self.image.crop((min_u, min_v, max_u, max_v))
            # Actualizar bounds a los nuevos límites
            self.set_bounds(ulx, uly, lrx, lry)
        else:
            print("Error: Recorte resultante vacío o fuera de la imagen.",
                  file=sys.stderr)

    def draw_shapefile(self, vector_rel_path, color='yellow', width=0.5, layer=None):
        """Dibuja un archivo vectorial (shapefile o geopackage) sobre la imagen.

        Args:
            vector_rel_path (str): Ruta relativa al archivo vectorial desde lanot_dir.
            color (str): Color de las líneas.
            width (float): Grosor de las líneas.
            layer (str, opcional): Nombre de la capa (solo para GeoPackage multi-capa).
        """
        debug_msg(f"draw_shapefile: {vector_rel_path} (layer={layer})")
        if self.image is None:
            return

        full_path = os.path.join(self.lanot_dir, vector_rel_path)

        # Solo las geometrías cuyo recuadro toca el de la imagen (con el
        # margen de _draw_path): las demás no dibujarían ningún punto. El
        # índice espacial del gpkg las descarta sin leerlas; con límites
        # invertidos (antimeridiano) no se filtra.
        b = self.bounds
        margin = 5.0
        bbox = None
        if b['ulx'] < b['lrx'] and b['lry'] < b['uly']:
            bbox = (b['ulx'] - margin, b['lry'] - margin,
                    b['lrx'] + margin, b['uly'] + margin)

        # Cache: (path, layer, bbox); el recuadro cambia con crop()
        cache_key = (full_path, layer, bbox)

        if cache_key not in self._shp_cache:
            try:
                debug_msg(f"Cargando vectorial: {full_path}")
                with fiona.open(full_path, layer=layer) as src:
                    feats = src.filter(bbox=bbox) if bbox else src
                    self._shp_cache[cache_key] = list(feats)
            except Exception as e:
                print(f"Error leyendo archivo vectorial {full_path}: {e}")
                return

        features = self._shp_cache[cache_key]
        draw = ImageDraw.Draw(self.image)
        debug_msg(f"Procesando {len(features)} geometrías...")

        line_width = max(1, int(width))

        for feature in features:
            geom = feature['geometry']
            if not geom:
                continue

            geom_type = geom['type']
            coords = geom['coordinates']

            if geom_type == 'LineString':
                paths = [coords]
            elif geom_type == 'MultiLineString':
                paths = coords
            elif geom_type == 'Polygon':
                # Todos los anillos: el exterior y los huecos
                paths = coords
            elif geom_type == 'MultiPolygon':
                paths = [ring for polygon in coords for ring in polygon]
            else:
                continue

            for path in paths:
                self._draw_path(draw, path, color, line_width, margin)

    # --- Nueva API basada en nombres de capa ---
    def add_layer(self, key, rel_path):
        """Agrega o actualiza una capa simbólica.

        Args:
            key (str): Nombre simbólico (ej: 'RIVERS'). Se normaliza a mayúsculas.
            rel_path (str): Ruta relativa al directorio lanot_dir.
        """
        self._layers[key.upper()] = rel_path

    def list_layers(self):
        """Devuelve lista de claves de capas disponibles."""
        return sorted(self._layers.keys())

    def draw_layer(self, key, color='yellow', width=0.5):
        """Dibuja una capa referenciada por nombre simbólico.

        Args:
            key (str): Clave de la capa (ej: 'COASTLINE'). No sensible a mayúsculas.
            color (str): Color de la línea.
            width (float): Grosor de línea.
        """
        if self.image is None:
            return
        layer_key = key.upper()
        if layer_key not in self._layers:
            print(
                f"Advertencia: capa '{key}' no registrada. Capas disponibles: {self.list_layers()}")
            return
        rel_path = self._layers[layer_key]
        self.draw_shapefile(rel_path, color=color, width=width)

    def draw_shape(self, shape, lon, lat, size, color):
        """Dibuja una figura geométrica de relleno sólido centrada en una coordenada geográfica.

        La posición se da en lon/lat y se convierte a píxeles vía _geo2pixel(),
        por lo que funciona igual sin importar el CRS/proyección activa.

        Args:
            shape (str): Tipo de figura ('triangle'; circle/square pendientes).
            lon, lat (float): Coordenadas geográficas del centroide de la figura.
            size (int): Tamaño en píxeles (lado de la base para triangle).
            color (str): Color de relleno.
        """
        if self.image is None:
            return
        center = self._geo2pixel(lon, lat)
        if center is None:
            debug_msg(f"draw_shape: posición ({lon}, {lat}) fuera de proyección, se omite.")
            return
        cx, cy = center
        draw = ImageDraw.Draw(self.image)

        if shape == 'triangle':
            # Triángulo equilátero, base horizontal, ápice hacia arriba,
            # centrado en el centroide (cx, cy).
            half_base = size / 2
            height = size * (3 ** 0.5) / 2
            points = [
                (cx, cy - 2 * height / 3),          # ápice
                (cx - half_base, cy + height / 3),  # base izquierda
                (cx + half_base, cy + height / 3),  # base derecha
            ]
            draw.polygon(points, fill=color)
        else:
            print(f"Advertencia: tipo de figura '{shape}' no soportado.", file=sys.stderr)

    def draw_grid(self, interval=15, color='gray', width=0.5, labels=False, label_size=None):
        """
        Dibuja una malla de latitud y longitud.
        
        Args:
            interval (int): Espacio en grados entre líneas (ej. 15).
            color (str): Color de las líneas.
            width (float): Grosor de las líneas.
            labels (bool): Si True, dibuja etiquetas con los valores de lat/lon.
            label_size (int, opcional): Tamaño de fuente para las etiquetas. 
                                        Si es None, se calcula automáticamente (0.8% del ancho).
        """
        if self.image is None:
            print("Advertencia: No hay imagen cargada para dibujar grilla.")
            return

        draw = ImageDraw.Draw(self.image)
        b = self.bounds
        
        # Verificar que los bounds estén inicializados
        if b['ulx'] == 0 and b['uly'] == 0 and b['lrx'] == 0 and b['lry'] == 0:
            print("Advertencia: Los límites geográficos (bounds) no están definidos. Use --bounds para especificarlos.")
            return
        
        # Calcular tamaño de etiqueta dinámico si no se especificó
        if label_size is None:
            # 0.8% del ancho de la imagen, mínimo 15px
            label_size = max(15, int(self.image.width * 0.008))
        
        # Pequeño margen para asegurar que las líneas cubran el borde
        margin = 2.0
        
        # Calcular número de muestras dinámicamente
        # Más muestras para proyecciones curvas (GOES), menos para lineales
        if self.use_proj:
            # Para proyecciones curvas, necesitamos más puntos
            n_samples = max(100, int(self.image.width / 10))
        else:
            # Para proyecciones lineales, bastan más puntos para suavidad
            n_samples = 50
        
        debug_msg(f"draw_grid: interval={interval}°, n_samples={n_samples}, "
                  f"image_size=({self.image.width}×{self.image.height}), "
                  f"labels={labels} (size={label_size}), use_proj={self.use_proj}")
        
        # Contador de líneas dibujadas
        lines_drawn = 0
        
        def draw_gridline(coords_pairs):
            """Dibuja una línea de grilla muestreando puntos y manejando discontinuidades."""
            nonlocal lines_drawn
            pixel_coords = []
            line_width = max(1, int(width))
            
            for lon, lat in coords_pairs:
                res = self._geo2pixel(lon, lat)
                
                # Verificar validez y rango
                if res and -50 <= res[0] <= self.image.width + 50 and -50 <= res[1] <= self.image.height + 50:
                    pixel_coords.extend(res)
                elif len(pixel_coords) >= 4:
                    # Discontinuidad: dibujar segmento acumulado
                    draw.line(pixel_coords, fill=color, width=line_width)
                    lines_drawn += 1
                    pixel_coords = []
            
            # Dibujar segmento final si existe
            if len(pixel_coords) >= 4:
                draw.line(pixel_coords, fill=color, width=line_width)
                lines_drawn += 1
        
        # --- Dibujar Meridianos (Longitud) ---
        start_lon = math.floor(b['ulx'] / interval) * interval
        end_lon = math.ceil(b['lrx'] / interval) * interval
        
        for lon in np.arange(start_lon, end_lon + interval, interval):
            lats = np.linspace(b['lry'] - margin, b['uly'] + margin, n_samples)
            draw_gridline([(lon, lat) for lat in lats])
        
        # --- Dibujar Paralelos (Latitud) ---
        start_lat = math.floor(b['lry'] / interval) * interval
        end_lat = math.ceil(b['uly'] / interval) * interval
        
        for lat in np.arange(start_lat, end_lat + interval, interval):
            lons = np.linspace(b['ulx'] - margin, b['lrx'] + margin, n_samples)
            draw_gridline([(lon, lat) for lon in lons])
        
        # Reportar resultado
        if lines_drawn > 0:
            print(f"Info: Grilla dibujada ({interval}°): {lines_drawn} segmentos de línea.")
        else:
            print(f"Advertencia: No se dibujó ninguna línea de grilla (interval={interval}°). Verifique que los bounds correspondan a la imagen.")
        
        # --- Etiquetas opcionales ---
        if labels:
            try:
                font = self._load_font(label_size)
                
                # Etiquetar meridianos (borde superior)
                for lon in np.arange(start_lon, end_lon + interval, interval):
                    res = self._geo2pixel(lon, b['uly'])
                    if res and 0 <= res[0] < self.image.width:
                        lon_val, direction = (abs(int(lon)), 'E' if lon >= 0 else 'W')
                        draw.text((res[0] + 2, 5), f"{lon_val}°{direction}", fill=color, font=font)
                
                # Etiquetar paralelos (borde izquierdo)
                for lat in np.arange(start_lat, end_lat + interval, interval):
                    res = self._geo2pixel(b['ulx'], lat)
                    if res and 0 <= res[1] < self.image.height:
                        lat_val, direction = (abs(int(lat)), 'N' if lat >= 0 else 'S')
                        draw.text((5, res[1] + 2), f"{lat_val}°{direction}", fill=color, font=font)
            except Exception as e:
                debug_msg(f"Error dibujando etiquetas: {e}")

    def draw_logo(self, logosize=128, position=3):
        """
        position: bitmask (0=Left, 1=Right) | (0=Top, 2=Bottom) 
        Ej: 0=UL, 1=UR, 2=LL, 3=LR
        """
        try:
            logo_path = os.path.join(
                self.lanot_dir, 'logos/lanot_negro_sn.png')
            logo = Image.open(logo_path)
        except FileNotFoundError:
            print("Logo no encontrado.")
            return

        # Mantener aspecto
        aspect = logo.height / logo.width
        new_h = int(logosize * aspect)
        logo = logo.resize((logosize, new_h), Image.Resampling.LANCZOS)

        pos_x = position & 1
        pos_y = position >> 1

        x = self.image.width - logosize - 10 if pos_x else 10
        y = self.image.height - new_h - 10 if pos_y else 10

        self.image.paste(logo, (x, y), logo)

    def draw_fecha(self, timestamp, position=2, fontsize=15, format="%Y/%m/%d %H:%MZ", color='white', bg_color=None):
        """
        Dibuja la fecha/hora en la imagen.

        Args:
            timestamp (datetime): Objeto datetime con la fecha/hora a dibujar
            position (int): Posición en la imagen (0=UL, 1=UR, 2=LL, 3=LR)
            fontsize (int): Tamaño de la fuente
            format (str): Formato de fecha usando códigos strftime (por defecto: "%Y/%m/%d %H:%MZ")
            color (str): Color del texto
            bg_color (str, opcional): Color de fondo semitransparente para mejorar
                legibilidad sobre imágenes claras/coloridas. None desactiva el fondo.
        """
        if self.image is None:
            return

        try:
            from datetime import datetime

            # Convertir timestamp a string usando el formato especificado
            if isinstance(timestamp, datetime):
                fecha_str = timestamp.strftime(format)
            else:
                # Si es un string, usarlo directamente
                fecha_str = str(timestamp)

            # Usar ImageDraw para dibujar texto
            draw = ImageDraw.Draw(self.image)
            font = self._load_font(fontsize)

            # Calcular el tamaño real del texto renderizado
            try:
                # draw.textbbox devuelve (left, top, right, bottom)
                left, top, right, bottom = draw.textbbox(
                    (0, 0), fecha_str, font=font)
                text_width = right - left
                text_height = bottom - top
            except (AttributeError, TypeError):
                # Fallback: aproximación si textsize no está disponible
                text_width = len(fecha_str) * int(fontsize * 0.65)
                text_height = int(fontsize * 1.2)

            pos_x = position & 1
            pos_y = position >> 1

            margin = max(10, fontsize)

            if pos_x:  # Right
                x = self.image.width - text_width - margin
            else:  # Left
                x = margin

            if pos_y:  # Bottom
                y = self.image.height - text_height - margin
            else:  # Top
                y = margin

            # Fondo semitransparente opcional, para legibilidad sobre fondos claros/coloridos
            if bg_color is not None:
                pad = max(4, fontsize // 4)
                bx0 = max(0, x - pad)
                by0 = max(0, y - pad)
                bx1 = min(self.image.width, x + text_width + pad)
                by1 = min(self.image.height, y + text_height + pad)
                overlay = Image.new('RGBA', (bx1 - bx0, by1 - by0),
                                    ImageColor.getrgb(bg_color) + (140,))
                self.image.paste(overlay, (bx0, by0), overlay)

            # Dibujar el texto
            draw.text((x, y), fecha_str, font=font, fill=color)

        except Exception as e:
            print(f"Error dibujando fecha: {e}")

    def draw_legend(self, items, position=2, fontsize=15, box_size=None,
                    padding=10, gap=6, margin=10, vertical_offset=0,
                    bg_color='white', text_color='black', border_color=None, border_width=1):
        """Dibuja una leyenda con recuadros de color y etiquetas.

        Args:
            items (list[tuple[str, tuple|str]]): Lista de (etiqueta, color).
            position (int): 0=UL, 1=UR, 2=LL, 3=LR.
            fontsize (int): Tamaño de fuente.
            box_size (int, opcional): Tamaño del cuadro de color. Por defecto = fontsize.
            padding (int): Relleno interno del fondo.
            gap (int): Espacio entre cuadro de color y texto.
            margin (int): Margen desde el borde de la imagen.
            vertical_offset (int): Desplazamiento vertical en píxeles desde el borde
                (positivo aleja del borde: hacia arriba si Bottom, hacia abajo si Top).
            bg_color (str|tuple): Color de fondo de la leyenda.
            text_color (str|tuple): Color del texto.
            border_color (str|tuple, opcional): Color del borde. None para sin borde.
            border_width (int): Grosor del borde si border_color no es None.
        """
        if self.image is None or not items:
            return

        box_size = box_size or fontsize
        draw = ImageDraw.Draw(self.image)
        font = self._load_font(fontsize)

        # Calcular dimensiones
        def text_width(s): return int(len(str(s)) * fontsize * 0.6)
        line_heights = [max(fontsize + 4, box_size) for _, _ in items]
        line_widths = [padding + box_size + gap +
                       text_width(label) + padding for label, _ in items]

        legend_width = max(line_widths)
        legend_height = padding + sum(line_heights) + padding

        # Calcular posición
        pos_x = position & 1
        pos_y = position >> 1

        x0 = self.image.width - legend_width - margin if pos_x else margin
        y0 = (self.image.height - legend_height - margin -
              vertical_offset) if pos_y else (margin + vertical_offset)
        x1 = x0 + legend_width
        y1 = y0 + legend_height

        # Dibujar fondo
        if border_color:
            draw.rectangle((x0, y0, x1, y1), fill=bg_color,
                           outline=border_color, width=border_width)
        else:
            draw.rectangle((x0, y0, x1, y1), fill=bg_color, outline=None)

        # Dibujar filas (cuadro de color + etiqueta)
        cy = y0 + padding
        for label, color in items:
            lh = max(fontsize + 4, box_size)

            # Cuadro de color
            bx0 = x0 + padding
            by0 = cy + (lh - box_size) // 2
            bx1 = bx0 + box_size
            by1 = by0 + box_size
            draw.rectangle((bx0, by0, bx1, by1), fill=color, outline=color)

            # Texto de etiqueta
            tx = bx1 + gap
            ty = cy + (lh - fontsize) // 2
            draw.text((tx, ty), str(label), font=font, fill=text_color)

            cy += lh

    def overlay_glm(self, glm_files, metadata, color=(255, 255, 0)):
        """
        Compone una capa de densidad GLM sobre self.image.

        Requiere que set_image() y set_bounds() hayan sido llamados previamente.
        Actualiza self.image con el resultado compuesto. Almacena el rango
        temporal de los archivos GLM en el objeto metadata recibido como
        'glm_time_start' y 'glm_time_end'.

        Args:
            glm_files (list[str]): Rutas a los archivos NetCDF GLM.
            metadata: Instancia de Metadata con 'crs' y 'bounds'.
            color (tuple): Color RGB base de los rayos. Default amarillo (255,255,0).
        """
        if self.image is None:
            print("Error overlay_glm: imagen no establecida.", file=sys.stderr)
            return

        try:
            from glm_renderer import render_glm_layer
        except ImportError as e:
            print(f"Error: no se pudo cargar glm_renderer ({e}). "
                  "Asegúrate de que glm_renderer.py y sus dependencias (netCDF4) estén instaladas.", file=sys.stderr)
            return

        # Inyectar tamaño de imagen en metadata para que el renderer use
        # las dimensiones reales en lugar del valor por defecto.
        metadata['image_size'] = (self.image.width, self.image.height)

        glm_layer = render_glm_layer(glm_files, metadata, base_color=color)
        if glm_layer is None:
            print("Advertencia: overlay_glm no generó capa (sin datos o error).",
                  file=sys.stderr)
            return

        self.image = Image.alpha_composite(
            self.image.convert('RGBA'), glm_layer).convert('RGB')
        debug_msg(f"overlay_glm: capa compuesta. Rango: "
                  f"{metadata.get('glm_time_start')} – {metadata.get('glm_time_end')}")

    def overlay_glm_grid(self, glm_files, metadata, product='FED',
                         cpt_obj=None, min_fed=0.1):
        """
        Compone una capa de un producto GLM grillado (FED/MFA/TOE) sobre self.image.

        Espejo cuantitativo de overlay_glm(): en lugar del glow de eventos del
        L2 LCFA, acumula los archivos GLMF de la ventana y los colorea por valor
        físico con `cpt_obj`. Requiere que set_image() y set_bounds() hayan sido
        llamados previamente. Almacena el rango temporal de la ventana en el
        objeto metadata como 'glm_time_start' y 'glm_time_end'.

        Args:
            glm_files (list[str]): Rutas a los NetCDF GLMF de la ventana.
            metadata: Instancia de Metadata con 'crs' y 'bounds'.
            product (str): 'FED', 'MFA' o 'TOE'.
            cpt_obj (ColorPaletteTable): paleta indexada por intervalo
                (colortables/glm_*.cpt).
            min_fed (float): FED acumulado mínimo para pintar una celda.
        """
        if self.image is None:
            print("Error overlay_glm_grid: imagen no establecida.", file=sys.stderr)
            return

        try:
            from glm_renderer import render_glm_grid_layer
        except ImportError as e:
            print(f"Error: no se pudo cargar glm_renderer ({e}). "
                  "Asegúrate de que glm_renderer.py y sus dependencias (rasterio, netCDF4) estén instaladas.", file=sys.stderr)
            return

        metadata['image_size'] = (self.image.width, self.image.height)

        glm_layer = render_glm_grid_layer(glm_files, metadata, product=product,
                                          cpt_obj=cpt_obj, min_fed=min_fed)
        if glm_layer is None:
            print("Advertencia: overlay_glm_grid no generó capa (sin datos o error).",
                  file=sys.stderr)
            return

        self.image = Image.alpha_composite(
            self.image.convert('RGBA'), glm_layer).convert('RGB')
        debug_msg(f"overlay_glm_grid: {product} compuesto. Rango: "
                  f"{metadata.get('glm_time_start')} – {metadata.get('glm_time_end')}")

    def parse_cpt(self, cpt_path):
        """
        Parsea un archivo CPT y devuelve una lista de items para la leyenda.
        Soporta formato discreto simple: valor r g b [etiqueta]
        """
        items = []
        if not os.path.exists(cpt_path):
            print(f"Advertencia: CPT {cpt_path} no encontrado.")
            return items

        try:
            with open(cpt_path, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith(('#', 'B', 'F', 'N')):
                        continue

                    parts = line.split()
                    # Formato esperado discreto: val r g b [label]
                    if len(parts) >= 4:
                        try:
                            # Intentamos parsear r,g,b
                            r, g, b = int(parts[1]), int(
                                parts[2]), int(parts[3])
                            color = (r, g, b)

                            # Etiqueta
                            if len(parts) > 4:
                                # Si hay más partes, unimos el resto como etiqueta
                                label = " ".join(parts[4:])
                            else:
                                label = parts[0]

                            items.append((label, color))
                        except ValueError:
                            # Si falla conversión a int, saltamos
                            continue
        except Exception as e:
            print(f"Error leyendo CPT: {e}")

        return items


def calculate_size(value, ref_size, default=0):
    """Calcula tamaño en píxeles: 0 < v < 1 es fracción de ref_size, v >= 1 son píxeles y 'N%' porcentaje.

    Es la única regla de tamaños de mapdrawer, geotiff2view y ash_view_generator
    (logo, fuente, figuras y grosor de capas).
    """
    if value is None:
        return default

    s_val = str(value).strip()
    if s_val.endswith('%'):
        try:
            pct = float(s_val[:-1])
            return int(ref_size * pct / 100.0)
        except ValueError:
            return default

    try:
        val = float(s_val)
        # Menor que 1: fracción de ref_size (0.1 = 10 %). 1 ya es un píxel, no
        # la imagen entera, que es lo que nadie quiere decir con '1'.
        if 0 < val < 1.0:
            return int(ref_size * val)
        return int(val)
    except ValueError:
        return default


def layer_width(width_arg, ref_size, name="--layer"):
    """Grosor de línea de una capa en píxeles, con la regla de calculate_size().

    Sin grosor, 1 px. Avisa cuando un grosor relativo pasa del 1 % del ancho:
    casi seguro es un grosor pensado en píxeles o puntos --en GMT o QGIS 0.5 es
    «línea fina»-- que aquí se lee como media imagen. Sólo avisa; el guion decide.
    """
    s_val = str(width_arg).strip() if width_arg is not None else ''
    if not s_val:
        s_val = '1'
    width = max(1, calculate_size(s_val, ref_size, 1))
    try:
        relative = s_val.endswith('%') or 0 < float(s_val) < 1.0
    except ValueError:
        relative = False
    if relative and ref_size and width > ref_size * 0.01:
        print(f"Advertencia: el grosor '{s_val}' de {name} da líneas de {width} px "
              f"({100.0 * width / ref_size:.0f} % del ancho). Un grosor relativo de "
              f"línea suele ser ~0.0005; para píxeles use un entero >= 1.",
              file=sys.stderr)
    return width


def _filas_vacias_al_norte(img, fill):
    """Cuántas filas seguidas, desde arriba, son todas del color de relleno.

    En RGBA cuenta como vacío lo transparente; en los demás modos, el propio
    valor de relleno (el índice de nodata en L/P, el negro en RGB).
    """
    arr = np.asarray(img)
    if img.mode == 'RGBA':
        vacia = (arr[..., 3] == 0).all(axis=1)
    elif arr.ndim == 3:
        vacia = (arr == np.asarray(fill, dtype=arr.dtype)).all(axis=(1, 2))
    else:
        vacia = (arr == fill).all(axis=1)
    return len(vacia) if vacia.all() else int(np.argmin(vacia))


def make_south_room(img, metadata, lat_south, compress=False, n_idx=None, resample='auto'):
    """
    Crea espacio vacío en la parte inferior de la imagen extendiendo los bounds al sur.

    Cuando el borde sur de los datos está al norte de lat_south, añade pad_px filas
    vacías en la parte inferior de la imagen (para colorbar u otros elementos). Los
    metadatos de bounds se actualizan para mantenerse en sincronía con los píxeles,
    garantizando una georreferencia correcta en MapDrawer.

    Modos:
      compress=False (default): Recorta del norte las filas VACÍAS que haya, hasta
          pad_px, y las pega vacías al sur. Si no alcanzan para la barra de color,
          agranda el lienzo hacia el sur, pero solo lo que la barra ocupa (el 10 %
          inferior de la imagen final), no hasta lat_south: en ese caso el mapa
          no llega a lat_south. Nunca recorta una fila con dato: hasta el
          2026-09-27 recortaba pad_px filas sin mirar, y una pasada corta de la
          cadena polar (borde sur en 16-28°N contra lat_south=11) perdía del 10 al
          67 % de su parte norte sin aviso. Crecer hasta lat_south tampoco sirve:
          una pasada que acaba en 28°N ganaba 17° de mapa vacío. Si el norte está
          vacío, el tamaño se conserva, como antes.
      compress=True: Comprime los datos al alto disponible (H - pad_px) y añade
          el espacio vacío al sur. El norte se preserva exactamente.

    Solo actúa si bounds están disponibles y el borde sur está al norte de lat_south.
    """
    bounds = metadata.get('bounds')
    if bounds is None:
        return img, metadata

    left, bottom, right, top = bounds
    if bottom <= lat_south:
        return img, metadata

    W, H = img.size
    dpp = (top - bottom) / H  # grados por píxel
    pad_px = math.ceil((bottom - lat_south) / dpp)

    # Comprimir necesita que quede alto para los datos; desplazar ya no, porque
    # el crecimiento está acotado por la barra y no por pad_px.
    if pad_px <= 0 or (compress and pad_px >= H):
        return img, metadata

    debug_msg(f"make_south_room: bottom={bottom:.4f}, lat_south={lat_south}, pad_px={pad_px}, compress={compress}")

    # Valor de relleno para filas vacías
    if img.mode == 'RGBA':
        fill = (0, 0, 0, 0)
    elif img.mode == 'RGB':
        fill = (0, 0, 0)
    else:  # L, P
        fill = n_idx if n_idx is not None else 0

    if compress:
        new_img = Image.new(img.mode, (W, H), fill)
        small = img.resize((W, H - pad_px), pil_resample(resample, img.mode))
        new_img.paste(small, (0, 0))
        new_top = top
        new_bottom = lat_south
        new_H = H
    else:
        # Del norte solo se cortan filas vacías. Si no alcanzan, se crece lo
        # justo para la barra: geotiff2view y mapdrawer la dibujan en las
        # 2*(alto//20) filas de abajo, o sea que hace falta que las libres
        # (recorte + crecer) sean al menos la décima parte de H + crecer.
        recorte = min(pad_px, _filas_vacias_al_norte(img, fill))
        crecer = min(pad_px - recorte, max(0, math.ceil((H - 10 * recorte) / 9)))
        if crecer:
            debug_msg(f"make_south_room: el norte tiene dato; se recortan {recorte} "
                      f"filas vacías y el lienzo crece {crecer} hacia el sur")
        new_H = H + crecer
        new_img = Image.new(img.mode, (W, new_H), fill)
        new_img.paste(img.crop((0, recorte, W, H)), (0, 0))
        new_top = top - recorte * dpp
        new_bottom = bottom - (recorte + crecer) * dpp  # ≈ lat_south si alcanzó

    metadata['bounds'] = (left, new_bottom, right, new_top)

    if 'nodata_mask' in metadata:
        mask = metadata['nodata_mask']
        new_mask = np.ones((new_H, W), dtype=bool)
        if compress:
            mask_img = Image.fromarray((mask * 255).astype(np.uint8))
            mask_small = mask_img.resize((W, H - pad_px), Image.Resampling.NEAREST)
            new_mask[:H - pad_px, :] = np.array(mask_small) > 127
        else:
            new_mask[:H - recorte, :] = mask[recorte:H, :]
        metadata['nodata_mask'] = new_mask

    return new_img, metadata


# --- Bloque Principal para pruebas ---


def main():
    from datetime import datetime, timezone

    parser = argparse.ArgumentParser(
        description="Herramienta de línea de comandos para dibujar mapas y decoraciones en imágenes.")
    # Permitir valores tipo "-121.0,31.0,-114.0,24.0" (bounds/clip) sin que argparse
    # los confunda con otra opción por empezar con '-'.
    parser._negative_number_matcher = re.compile(r'^-[-\d.,]+$')

    parser.add_argument(
        "input_image", help="Ruta de la imagen de entrada (PNG, JPG, etc.)")
    parser.add_argument(
        "--output", "-o", help="Ruta de la imagen de salida. Por defecto sobreescribe la entrada.")

    # Límites
    parser.add_argument(
        "--bounds", help="Límites geográficos: 'ULX,ULY,LRX,LRY' (separados por coma). Use formato --bounds=... si inicia con negativo.")
    parser.add_argument(
        "--clip", help="Recortar imagen a límites: ULX,ULY,LRX,LRY (separados por coma) o nombre de región")

    # Capas
    parser.add_argument("--layer", action="append",
                        help="Capa a dibujar: NOMBRE:COLOR:GROSOR[:LABELS]. GROSOR < 1 es fracción "
                             "del ancho de la imagen, >= 1 píxeles, N%% porcentaje; sin GROSOR, 1 px "
                             "(ej: COASTLINE:blue:0.0005, grid15:white:1:labels)")
    parser.add_argument("--shape", action="append",
                        help="Figura geométrica de relleno sólido: TIPO:LON:LAT:TAMAÑO:COLOR "
                             "(ej: triangle:-99.13:19.43:0.02:red). Tipos soportados: triangle. "
                             "TAMAÑO sigue la misma convención que --logo-size (px, fracción o %%).")

    # Proyección
    parser.add_argument(
        "--crs", help="Sistema de coordenadas (ej: 'epsg:4326', cadena Proj4 o WKT).")

    # Logo
    parser.add_argument("--logo-pos", type=int,
                        choices=[0, 1, 2, 3], help="Posición del logo (0-3)")
    parser.add_argument(
        "--logo-size", help="Tamaño del logo: fracción del ancho si es < 1, píxeles si es >= 1, o porcentaje (N%%)")

    # Fecha
    parser.add_argument(
        "--timestamp", help="Texto de la fecha/hora a mostrar.")
    parser.add_argument("--timestamp-pos", type=int, choices=[
                        0, 1, 2, 3], help="Posición de la fecha (0-3). Si se especifica sin --timestamp, usa fecha actual.")
    parser.add_argument(
        "--font-size", help="Tamaño de fuente: fracción del ancho si es < 1, píxeles si es >= 1, o porcentaje (N%%)")
    parser.add_argument("--font-color", default="yellow",
                        help="Color de fuente")
    parser.add_argument("--font-bg", default=None,
                        help="Color de fondo semitransparente detrás de la fecha (ej. 'black'). "
                             "Por defecto no se dibuja fondo.")

    # Leyenda
    parser.add_argument("--cpt", help="Archivo CPT para generar leyenda")
    parser.add_argument("--colorbar", action="store_true",
                        help="Dibujar barra de colores continua. Usa el colormap embebido en el "
                             "TIFF o, como fallback, el archivo --cpt.")
    parser.add_argument("--colorbar-text-pos", choices=['below', 'middle', 'above'], default=None,
                        help="Posición del texto en la barra de colores (below/middle/above, default: below). "
                             "Implica --colorbar si no se especifica.")
    parser.add_argument(
        "--metadata",  "-m", help="Item de STAC escrito por 'hpsv -j' (CRS, límites y fecha) para imágenes sin "
                                  "georreferencia. Con varios activos (-B) se usa el que se llama como la imagen.")
    parser.add_argument("--legend-pos", type=int,
                        choices=[0, 1, 2, 3], help="Posición de la leyenda (0-3)")
    parser.add_argument("--scale", "-s", type=float,
                        help="Factor de escala para redimensionar la imagen (ej. 0.5)")
    parser.add_argument("--outsize",
                        help="Tamaño de salida: '512' o '512x' = ancho, 'x300' = alto, '200x200' = exacto")
    parser.add_argument("--resample", choices=RESAMPLE_CHOICES, default="auto",
                        help="Filtro para --scale, --outsize, --lat-south --compress y --o_crs. "
                             "'nearest' no interpola en ningún paso; 'average' promedia (útil para reducir mucho). "
                             "'auto' (por omisión): lanczos al escalar, bilinear al reproyectar. "
                             "Las imágenes con paleta (modo P) siempre usan nearest.")

    parser.add_argument("--lat-south", type=float, metavar="LAT",
                        help="Latitud límite sur: crea espacio vacío debajo de esa latitud para la barra de color. "
                             "Solo actúa si los bounds son geográficos y el borde sur de los datos está al norte de LAT.")
    parser.add_argument("--compress", action="store_true",
                        help="Con --lat-south: comprime los datos en lugar de desplazarlos (preserva el norte exacto).")

    parser.add_argument("--jpeg", "-j", action="store_true",
                        help="Guardar salida en formato JPEG (por defecto PNG)")
    parser.add_argument("--o_crs",
                        help="Reproyectar la salida a este CRS antes de dibujar (ej: 'epsg:3857', 'epsg:4326'). "
                             "Requiere que los metadatos tengan CRS y bounds.")
    parser.add_argument("--stac", nargs='?', const=True, metavar="RUTA",
                        help="Escribir un Item de STAC de la imagen de salida. Sin RUTA va junto a la "
                             "imagen como <id>.json; RUTA puede ser un archivo o un directorio. Con "
                             "--metadata el Item enlaza al de hpsv (derived_from) y hereda su huella. "
                             "No sustituye al sidecar plano de --o_crs.")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Mostrar mensajes de depuración")

    # GLM overlay
    parser.add_argument("--glm", nargs='+', metavar="FILE",
                        help="Archivos NetCDF GLM a sobreponer sobre la imagen base.")
    parser.add_argument("--glm-color", default="yellow",
                        choices=["yellow", "magenta", "white"],
                        help="Color base de los rayos GLM (default: yellow).")

    # GLM grillado (productos GLMF: FED / MFA / TOE)
    parser.add_argument("--glm-grid", nargs='+', metavar="FILE",
                        help="Archivos NetCDF GLM grillados (GLMF) a acumular y "
                             "sobreponer. Requiere --cpt con una paleta glm_*.cpt.")
    parser.add_argument("--glm-product", default="FED",
                        choices=["FED", "MFA", "TOE"],
                        help="Producto grillado a renderizar (default: FED).")
    parser.add_argument("--glm-min-fed", type=float, default=0.1,
                        help="FED acumulado mínimo para pintar una celda "
                             "(default: 0.1). Aplica también a MFA y TOE, que se "
                             "enmascaran con el FED de la misma ventana.")

    args = parser.parse_args()

    if args.glm and args.glm_grid:
        parser.error("--glm y --glm-grid son mutuamente excluyentes: "
                     "el primero sobrepone eventos del L2 LCFA y el segundo "
                     "un producto grillado GLMF.")

    global VERBOSE
    VERBOSE = args.verbose

    # 1. Cargar imagen
    if not os.path.exists(args.input_image):
        print(
            f"Error: Imagen '{args.input_image}' no encontrada.", file=sys.stderr)
        sys.exit(1)

    # Intentar extraer metadatos si es GeoTIFF y rasterio está disponible
    metadata = Metadata()

    _input_ext = os.path.splitext(args.input_image)[1].lower()
    if HAS_RASTERIO and _input_ext in ('.tif', '.tiff'):
        debug_msg(
            f"Intentando leer metadatos con rasterio de {args.input_image}")
        try:
            with rasterio.open(args.input_image) as src:
                debug_msg(
                    f"Rasterio info - CRS: {src.crs}, Bounds: {src.bounds}, Tags: {list(src.tags().keys())}")
                metadata = Metadata.from_rasterio(src)
        except Exception as e:
            debug_msg(f"Excepción leyendo rasterio: {e}")
            pass

    # Item de STAC de hpsv -j: tiene prioridad sobre lo leído del archivo.
    # Falla en voz alta: sin él la imagen se decora sin georreferencia y el
    # error sólo se vería en el producto publicado.
    if args.metadata:
        if not os.path.exists(args.metadata):
            print(f"Error: --metadata '{args.metadata}' no existe.", file=sys.stderr)
            sys.exit(1)
        try:
            external_meta = Metadata.from_stac_item_file(
                args.metadata, image_path=args.input_image)
        except (ValueError, OSError) as e:
            print(f"Error leyendo --metadata '{args.metadata}': {e}", file=sys.stderr)
            sys.exit(1)
        debug_msg(f"Cargando metadatos externos: {external_meta.to_dict()}")

        # crs y bounds llegan juntos: son la rejilla del mismo activo.
        for key in ['crs', 'bounds', 'timestamp', 'satellite']:
            if key in external_meta:
                metadata[key] = external_meta[key]

    # Para --stac: el Item de origen y la rejilla de ENTRADA, tomada antes de
    # --lat-south (que añade filas vacías) y de --o_crs (cuyo rectángulo tiene
    # esquinas de nodato). De ahí sale la huella cuando no se hereda.
    stac_source = None
    stac_meta = {}
    stac_input_grid = None
    if args.stac:
        stac_meta = metadata.to_dict()
        if args.metadata:
            with open(args.metadata) as f:
                stac_source = json.load(f)
            for key in ('product', 'band'):
                if key in external_meta:
                    stac_meta[key] = external_meta[key]
        if metadata.get('crs') and metadata.get('bounds') is not None:
            stac_input_grid = (metadata['crs'], tuple(metadata['bounds']))

    # Con --clip sobre un GeoTIFF basta leer la ventana del recorte (ver
    # LazyGeoTIFF). --scale, --lat-south y --o_crs transforman la imagen
    # entera antes del recorte, así que con ellos se lee completa.
    img = None
    if (args.clip and _input_ext in ('.tif', '.tiff') and not args.scale
            and args.lat_south is None and not getattr(args, 'o_crs', None)):
        img = LazyGeoTIFF.open(args.input_image)
    if img is None:
        try:
            img = Image.open(args.input_image).convert(
                "RGB")  # Asegurar RGB para dibujar
        except Exception as e:
            print(f"Error abriendo imagen: {e}", file=sys.stderr)
            sys.exit(1)

    if args.scale and args.outsize:
        print("Error: --scale y --outsize son mutuamente excluyentes.", file=sys.stderr)
        sys.exit(1)

    if args.scale:
        if args.scale <= 0:
            print("Error: El factor de escala debe ser mayor que 0.", file=sys.stderr)
            sys.exit(1)
        new_w = max(1, int(img.width * args.scale))
        new_h = max(1, int(img.height * args.scale))
        debug_msg(
            f"Escalando imagen de {img.size} a {(new_w, new_h)} (Factor: {args.scale})")
        img = img.resize((new_w, new_h), resample=pil_resample(args.resample, img.mode))

    # Espacio sur para la colorbar (--lat-south). Se aplica ya escalada la
    # imagen y antes de cualquier reproyección, para que bounds y píxeles
    # entren juntos al resto del flujo.
    if args.lat_south is not None:
        b = metadata.get('bounds')
        if b is None:
            print("Advertencia: --lat-south requiere bounds en los metadatos. Se omite.", file=sys.stderr)
        elif abs(b[0]) > 360 or abs(b[2]) > 360 or abs(b[1]) > 90 or abs(b[3]) > 90:
            print("Advertencia: --lat-south requiere bounds geográficos (lat/lon). Se omite.", file=sys.stderr)
        else:
            img, metadata = make_south_room(img, metadata, args.lat_south,
                                            compress=args.compress,
                                            resample=args.resample)

    # Reproyección de salida (--o_crs): ocurre ANTES de dibujar overlays
    dst_transform = None
    o_crs_used = args.o_crs if hasattr(args, 'o_crs') else None
    if o_crs_used:
        src_crs = metadata.get('crs')
        if not src_crs:
            print("Error: --o_crs requiere que los metadatos tengan 'crs'. "
                  "Usa --metadata o asegúrate de que la imagen tenga CRS.", file=sys.stderr)
            sys.exit(1)
        if 'bounds' not in metadata:
            print("Error: --o_crs requiere que los metadatos tengan 'bounds'.", file=sys.stderr)
            sys.exit(1)
        src_bounds = tuple(metadata['bounds'])  # (left, bottom, right, top)
        print(f"Info: Reproyectando de '{_crs_label(src_crs)}' a '{o_crs_used}'...")
        try:
            img, dst_transform, dst_w, dst_h, new_bounds = warp_pil_image(
                img, src_crs, src_bounds, o_crs_used, resample=args.resample)
            metadata['crs'] = o_crs_used
            metadata['bounds'] = list(new_bounds)
            debug_msg(f"Reproyección completada. Nuevo tamaño: {img.size}, nuevos bounds: {new_bounds}")
        except Exception as e:
            print(f"Error durante la reproyección: {e}", file=sys.stderr)
            sys.exit(1)

    # 2. Inicializar MapDrawer
    target_crs = args.crs if args.crs else metadata.get('crs')
    if target_crs and target_crs == metadata.get('crs'):
        print(f"Info: Usando CRS detectado: {_crs_label(target_crs)}")
    debug_msg(f"Inicializando MapDrawer con CRS: {target_crs}")
    mapper = MapDrawer(target_crs=target_crs)
    mapper.set_image(img)

    # 3. Establecer límites
    bounds_set = False
    if args.bounds:
        if ',' in args.bounds:
            try:
                b_vals = [float(x) for x in args.bounds.split(',')]
                if len(b_vals) == 4:
                    mapper.set_bounds(*b_vals)
                    debug_msg(f"Usando bounds manuales: {b_vals}")
                    bounds_set = True
                else:
                    print(
                        "Error: --bounds requiere 4 valores: ULX,ULY,LRX,LRY", file=sys.stderr)
            except ValueError:
                print(
                    "Error: Formato de --bounds inválido. Use números separados por coma.", file=sys.stderr)
        else:
            if mapper.load_bounds_from_csv(args.bounds):
                debug_msg(f"Usando bounds por nombre: {args.bounds}")
                bounds_set = True
    elif 'bounds' in metadata:
        bounds = metadata.get_mapdrawer_bounds()
        if bounds:
            ulx, uly, lrx, lry = bounds
            # Detect projected (non-lat/lon) bounds: lat/lon must be in [-180,180] x [-90,90]
            is_projected = (abs(ulx) > 360 or abs(lrx) > 360 or
                            abs(uly) > 90 or abs(lry) > 90)
            if mapper.use_proj and is_projected:
                # Bounds are in projected (meter) coordinates
                b = metadata['bounds']
                mapper.set_projected_bounds(min_x=b[0], min_y=b[1],
                                            max_x=b[2], max_y=b[3])
                print(f"Info: Usando límites proyectados detectados.")
            else:
                mapper.set_bounds(*bounds)
                print(f"Info: Usando límites detectados: {bounds}")
            bounds_set = True
    else:
        debug_msg("No se establecieron límites (bounds).")

    # 4. Recorte (Clip)
    if args.clip:
        if ',' in args.clip:
            try:
                c_vals = [float(x) for x in args.clip.split(',')]
                if len(c_vals) == 4:
                    mapper.crop(*c_vals)
                else:
                    print(
                        "Error: --clip requiere 4 valores: ULX,ULY,LRX,LRY", file=sys.stderr)
            except ValueError:
                print(
                    "Error: Formato de --clip inválido. Use números separados por coma.", file=sys.stderr)
        else:
            # Intentar buscar por nombre de región
            bounds = mapper.get_region_bounds(args.clip)
            if bounds:
                debug_msg(f"Recortando a región '{args.clip}': {bounds}")
                mapper.crop(*bounds)
            else:
                print(
                    f"Error: Región de recorte '{args.clip}' no encontrada.", file=sys.stderr)

    # Si el recorte no se hizo (región inválida o vacía), la imagen completa
    if isinstance(mapper.image, LazyGeoTIFF):
        mapper.set_image(mapper.image.load())

    # 4b. Redimensionar a tamaño absoluto post-recorte
    if args.outsize:
        m = re.fullmatch(r'(\d+)?x(\d+)?|(\d+)', args.outsize)
        if not m:
            print(f"Error: formato de --outsize inválido '{args.outsize}'. "
                  "Use '512', '512x', 'x300' o '200x200'.", file=sys.stderr)
            sys.exit(1)
        src = mapper.image
        if m.group(3):  # solo número: ancho
            new_w = int(m.group(3))
            new_h = max(1, int(src.height * new_w / src.width))
        else:
            w_str, h_str = m.group(1), m.group(2)
            if w_str and h_str:  # WxH exacto
                new_w, new_h = int(w_str), int(h_str)
            elif w_str:          # Wx — solo ancho
                new_w = int(w_str)
                new_h = max(1, int(src.height * new_w / src.width))
            else:                # xH — solo alto
                new_h = int(h_str)
                new_w = max(1, int(src.width * new_h / src.height))
        debug_msg(f"Redimensionando imagen de {src.size} a ({new_w}, {new_h}) (--outsize {args.outsize})")
        mapper.set_image(src.resize((new_w, new_h),
                                    resample=pil_resample(args.resample, src.mode)))

    # Calcular tamaños dinámicos respecto a la imagen post-recorte
    img_width = mapper.image.width

    # Logo: 10% del ancho, mínimo 64px
    default_logo = max(64, int(img_width * 0.10))
    logo_size = calculate_size(args.logo_size, img_width, default_logo)

    # Fuente: 1.5% del ancho, mínimo 15px
    default_font = max(15, int(img_width * 0.015))
    font_size = calculate_size(args.font_size, img_width, default_font)

    # 5. Overlay GLM (antes de capas vectoriales para que queden encima)
    if args.glm:
        GLM_COLOR_MAP = {
            'yellow':  (255, 255, 0),
            'magenta': (255, 0, 255),
            'white':   (255, 255, 255),
        }
        glm_color = GLM_COLOR_MAP.get(args.glm_color, (255, 255, 0))
        mapper.overlay_glm(args.glm, metadata, color=glm_color)
    elif args.glm_grid:
        if not HAS_CPT:
            print("Error: --glm-grid requiere colorpalettetable.", file=sys.stderr)
        elif not args.cpt:
            print(f"Error: --glm-grid requiere --cpt (ej. "
                  f"glm_{args.glm_product.lower()}.cpt).", file=sys.stderr)
        else:
            grid_cpt = ColorPaletteTable(resolve_cpt_path(args.cpt))
            mapper.overlay_glm_grid(args.glm_grid, metadata,
                                    product=args.glm_product,
                                    cpt_obj=grid_cpt,
                                    min_fed=args.glm_min_fed)

    # 6. Dibujar capas
    if args.layer and bounds_set:
        for layer_def in args.layer:
            parts = layer_def.split(':')
            name = parts[0]
            color = parts[1] if len(parts) > 1 else 'yellow'
            width_arg = parts[2] if len(parts) > 2 else None
            width = layer_width(width_arg, img_width, name=f"--layer {layer_def}")
            
            # Detectar si la capa solicitada es una grilla
            if name.startswith('grid'):
                try:
                    # Extraer el número (ej: grid15 -> 15)
                    interval = int(name.replace('grid', ''))
                except ValueError:
                    interval = 10  # Valor por defecto si solo ponen 'grid'

                # Verificar si se pidieron etiquetas (cuarto parámetro)
                labels = False
                if len(parts) > 3 and parts[3].lower() in ('labels', 'label', 'l'):
                    labels = True
                
                mapper.draw_grid(interval=interval, color=color, width=width, labels=labels)
            else:
                mapper.draw_layer(name, color=color, width=width)
    elif args.layer and not bounds_set:
        print("Advertencia: Se pidieron capas pero no se definieron límites (--bounds).")

    # 6b. Dibujar figuras geométricas
    if args.shape and bounds_set:
        for shape_def in args.shape:
            parts = shape_def.split(':')
            if len(parts) < 5:
                print(f"Advertencia: --shape mal formado: '{shape_def}'. Se omite.", file=sys.stderr)
                continue
            shape_type = parts[0]
            try:
                lon = float(parts[1])
                lat = float(parts[2])
            except ValueError:
                print(f"Advertencia: coordenadas inválidas en --shape '{shape_def}'. Se omite.", file=sys.stderr)
                continue
            default_size = max(8, int(img_width * 0.02))
            size = calculate_size(parts[3], img_width, default_size)
            color = parts[4]
            mapper.draw_shape(shape_type, lon, lat, size, color)
    elif args.shape and not bounds_set:
        print("Advertencia: Se pidieron figuras pero no se definieron límites (--bounds).")

    # 6. Logo
    if args.logo_pos is not None:
        mapper.draw_logo(logosize=logo_size, position=args.logo_pos)

    # 7. Fecha
    # Solo mostrar fecha si se especificó --timestamp o --timestamp-pos
    ts = None
    pos = None

    if args.timestamp:
        # Usuario especificó texto explícito
        ts = args.timestamp
        pos = args.timestamp_pos if args.timestamp_pos is not None else 2
    elif args.timestamp_pos is not None:
        # Completar metadatos faltantes desde el nombre del archivo
        metadata.enrich_from_filename(args.input_image)
        debug_msg(f"Metadatos del archivo: satellite={metadata.get('satellite')}, "
                  f"product={metadata.get('product')}, sensor={metadata.get('sensor')}")
        # Si hay datos GLM, usar cadena unificada ABI/GLM
        if metadata.get('glm_time_start'):
            ts = metadata.format_timestamp_glm()
        else:
            ts = metadata.format_timestamp(include_satellite=True, include_product=True)
        if not ts:
            ts = datetime.now(timezone.utc).strftime("%Y/%m/%d %H:%MZ")
        pos = args.timestamp_pos
    else:
        # No se especificó posición: solo informar si se detecta fecha, pero NO dibujar por defecto
        metadata.enrich_from_filename(args.input_image)
        detected = metadata.format_timestamp(include_satellite=True, include_product=True)
        if detected:
            print(f"Info: Fecha detectada: {detected}")

    if ts is not None and pos is not None:
        mapper.draw_fecha(ts, position=pos, fontsize=font_size,
                          color=args.font_color, bg_color=args.font_bg)

    # --colorbar-text-pos implica --colorbar; normalizar default
    if args.colorbar_text_pos is not None:
        args.colorbar = True
    else:
        args.colorbar_text_pos = 'below'

    # 8. Leyenda categórica (--cpt --legend-pos, sin --colorbar)
    if args.cpt and args.legend_pos is not None and not args.colorbar:
        items = mapper.parse_cpt(args.cpt)
        if items:
            v_offset = 0
            if pos is not None and pos == args.legend_pos:
                v_offset = int(font_size * 2.5)
            mapper.draw_legend(items, position=args.legend_pos,
                               fontsize=font_size, vertical_offset=v_offset)

    # 9. Barra de colores continua (--colorbar)
    if args.colorbar:
        cpt_obj = None
        if HAS_CPT:
            # Prioridad 1: tag de texto 'colormap' embebido (CSPP VIIRS ATMOS)
            if HAS_RASTERIO:
                try:
                    with rasterio.open(args.input_image) as src:
                        tags = src.tags()
                        if 'colormap' in tags:
                            tiff_offset = float(tags.get('offset', 0))
                            tiff_scale = float(tags.get('scale', 1.0))
                            cpt_obj = ColorPaletteTable.from_tiff_colormap(
                                tags['colormap'], tiff_offset=tiff_offset, tiff_scale=tiff_scale)
                            debug_msg("Colorbar: usando colormap de tag de texto del TIFF.")
                        else:
                            # Guardar para Prioridad 3; no asignar aún
                            try:
                                _rasterio_cm = src.colormap(1)
                                _phys_min  = float(tags['colormap_min'])  if 'colormap_min'  in tags else None
                                _phys_max  = float(tags['colormap_max'])  if 'colormap_max'  in tags else None
                                _n_colors  = int(tags['colormap_size'])   if 'colormap_size' in tags else None
                                _units     = tags.get('colormap_units')
                            except Exception:
                                _rasterio_cm = None
                                _phys_min = _phys_max = _n_colors = _units = None
                except Exception as e:
                    debug_msg(f"No se pudo leer colormap del TIFF: {e}")
                    _rasterio_cm = None
                    _phys_min = _phys_max = _n_colors = _units = None
            else:
                _rasterio_cm = None
                _phys_min = _phys_max = _n_colors = _units = None
            # Prioridad 2: --cpt externo (el usuario lo pidió explícitamente)
            if cpt_obj is None and args.cpt:
                try:
                    cpt_path = resolve_cpt_path(args.cpt)
                    cpt_obj = ColorPaletteTable(cpt_path)
                    debug_msg(f"Colorbar: usando paleta externa {cpt_path}.")
                except Exception as e:
                    debug_msg(f"No se pudo cargar CPT {args.cpt}: {e}")
            # Prioridad 3: colormap nativo del TIFF (paleta rasterio estándar)
            if cpt_obj is None and _rasterio_cm:
                cpt_obj = ColorPaletteTable.from_rasterio_colormap(
                    _rasterio_cm, phys_min=_phys_min, phys_max=_phys_max, n_colors=_n_colors)
                if _units:
                    cpt_obj.units = _units
                debug_msg("Colorbar: usando colormap nativo del TIFF.")
            if cpt_obj is None:
                print("Advertencia: --colorbar requiere colormap en el TIFF o --cpt. Se omite.", file=sys.stderr)
        else:
            print("Advertencia: colorpalettetable no disponible. Se omite --colorbar.", file=sys.stderr)

        if cpt_obj is not None and cpt_obj.palette:
            # Propagar unidades desde metadatos si el CPT no las tiene
            if not cpt_obj.units and metadata.get('units'):
                cpt_obj.units = metadata['units']
            if mapper.image:
                img = mapper.image

            # --- Conversión opcional K -> C para la colorbar ---
            # Se desplazan min_val/max_val/offset por la misma constante para no
            # alterar (min_val - offset) * scale_factor, que es lo que define qué
            # tramo de la paleta se pinta en la barra (ver _draw_colorbar).
            if CONVERT_KELVIN_TO_CELSIUS and cpt_obj.units and cpt_obj.units.strip().upper() in ('K', 'KELVIN'):
                delta = -273.15
                cpt_obj.min_val += delta
                cpt_obj.max_val += delta
                cpt_obj.offset += delta
                cpt_obj.units = 'C'

            # --- Ajuste de posición vertical dinámico ---
            barsz = img.height // 20
            offset = 2.0 * barsz  # posición base (igual que antes del ajuste)

            # Solo ajustamos si hay fecha dibujada en una esquina inferior (LL/LR);
            # si no hay nada abajo con qué encimarse, no tocamos la posición.
            fecha_abajo = ts is not None and pos in (2, 3)
            if fecha_abajo:
                aspect_ratio = img.width / img.height
                # Si el AR es muy alargado (ej. > 2.0), subimos la barra
                # El valor 2.0 es el umbral, el 0.5 controla la sensibilidad del ajuste
                threshold = 2.0
                if aspect_ratio > threshold:
                    offset = (2.0 * barsz) + ((aspect_ratio - threshold) * barsz * 0.8)

                # Clamp de seguridad: que la barra nunca se salga por el borde superior
                max_offset = img.height - barsz
                offset = min(offset, max_offset)

            cpt_obj.draw_legend(ImageDraw.Draw(img), 0, int(img.height - offset),
                                img.width, barsz, font_size=barsz // 2,
                                text_pos=args.colorbar_text_pos)

    # 10. Guardar
    # Recuperar la imagen del mapper por si hubo recorte (crop genera nueva instancia)
    if mapper.image:
        img = mapper.image

    default_ext = ".jpg" if args.jpeg else ".png"
    base_name = os.path.splitext(os.path.basename(args.input_image))[0]

    if args.output:
        # Si es un directorio (existente o termina en /), construir ruta con nombre de entrada
        if os.path.isdir(args.output) or args.output.endswith(os.sep):
            output_path = os.path.join(
                args.output, f"{base_name}{default_ext}")
        else:
            output_path = args.output
    else:
        # Si no se especifica salida:
        # - Si es PNG y no se pide JPEG, sobreescribir (comportamiento original para PNG)
        # - Si es TIF u otro, o se pide JPEG, guardar con nueva extensión en directorio actual
        input_ext = os.path.splitext(args.input_image)[1].lower()
        if input_ext == '.png' and not args.jpeg:
            output_path = args.input_image
        else:
            output_path = f"{base_name}{default_ext}"

    try:
        out_ext = os.path.splitext(output_path)[1].lower()
        if dst_transform is not None and out_ext in ('.tif', '.tiff') and HAS_RASTERIO:
            # Escribir GeoTIFF con georreferencia
            from rasterio.crs import CRS as RioCRS
            from rasterio.enums import ColorInterp
            arr = np.array(img)
            n_bands = arr.shape[2] if arr.ndim == 3 else 1
            # Asignar interpretación de color: RGB + alpha si hay 4 bandas
            if n_bands == 4:
                color_interps = [ColorInterp.red, ColorInterp.green,
                                 ColorInterp.blue, ColorInterp.alpha]
            else:
                color_interps = None
            with rasterio.open(
                output_path, 'w',
                driver='GTiff',
                height=arr.shape[0],
                width=arr.shape[1],
                count=n_bands,
                dtype=arr.dtype,
                crs=RioCRS.from_user_input(o_crs_used),
                transform=dst_transform,
            ) as dst:
                for i in range(n_bands):
                    dst.write(arr[:, :, i] if arr.ndim == 3 else arr, i + 1)
                if color_interps:
                    dst.colorinterp = color_interps
            print(f"GeoTIFF guardado en {output_path}")
        else:
            # zlib nivel 1 (el de hpsv): ~3x más rápido que el 6 por defecto
            # de Pillow, ~12 % más grande. Pillow lo ignora en JPEG.
            img.save(output_path, compress_level=1)
            print(f"Imagen guardada en {output_path}")
            # Sidecar JSON cuando se usó --o_crs y la salida no es GeoTIFF
            if o_crs_used and metadata:
                sidecar_path = os.path.splitext(output_path)[0] + ".json"
                try:
                    metadata.save_json(sidecar_path)
                    print(f"Sidecar de metadatos guardado en {sidecar_path}")
                except Exception as je:
                    print(f"Advertencia: No se pudo guardar el sidecar JSON: {je}", file=sys.stderr)
    except Exception as e:
        print(f"Error guardando imagen: {e}", file=sys.stderr)
        sys.exit(1)

    # Item de STAC (--stac). Falla en voz alta, como 'hpsv -j': un Item sin
    # huella o sin fecha es un huérfano que ningún catálogo encuentra.
    if args.stac:
        import stac_item
        out_grid = mapper.output_grid()
        # Con recorte o límites manuales la huella es la caja de la salida;
        # sin ellos, la del Item de origen o la de la rejilla de entrada.
        if args.clip or args.bounds:
            fp_grid = (target_crs, out_grid) if out_grid else None
        elif stac_source:
            fp_grid = None
        else:
            fp_grid = stac_input_grid
        if args.cpt:
            stac_meta['cpt'] = os.path.basename(args.cpt)
        try:
            path = stac_item.emit(args.stac, output_path, target_crs, out_grid,
                                  img.size, stac_meta, 'mapdrawer',
                                  footprint_grid=fp_grid,
                                  source_item=stac_source,
                                  source_path=args.metadata)
            print(f"Item de STAC guardado en {path}")
        except Exception as e:
            print(f"Error escribiendo el Item de STAC: {e}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
