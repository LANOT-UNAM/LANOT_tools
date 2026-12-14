#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
metadata - Lightweight metadata container for GeoTIFF and satellite imagery.

Provides a dict-based container with helper methods for common operations like
bounds format conversion and JSON serialization.

Autor: Alejandro Aguilar Sierra
LANOT - Laboratorio Nacional de Observación de la Tierra
"""

import json
import os
import re
from datetime import datetime

class Metadata:
    """
    Lightweight wrapper around dict for GeoTIFF metadata with conversion helpers.
    
    Stores metadata as a dictionary with helper methods for common operations:
    - Bounds format conversion (rasterio ↔ MapDrawer)
    - JSON serialization/deserialization
    - Factory methods for common sources (rasterio, JSON files)
    
    Usage:
        # Create and populate
        meta = Metadata(crs='goes16', bounds=(-120, 20, -80, 50))
        meta['timestamp'] = '2026-01-30T12:00:00Z'
        
        # Dict-like access
        if 'crs' in meta:
            print(meta['crs'])
        
        # Helper methods
        ulx, uly, lrx, lry = meta.get_mapdrawer_bounds()
        meta.save_json('output.json')
    """
    
    def __init__(self, **kwargs):
        """Initialize with optional keyword arguments as metadata fields."""
        self._data = kwargs
    
    def __getitem__(self, key):
        """Dict-like access: metadata['key']"""
        return self._data[key]
    
    def __setitem__(self, key, value):
        """Dict-like assignment: metadata['key'] = value"""
        self._data[key] = value
    
    def get(self, key, default=None):
        """Dict-like get with default: metadata.get('key', default)"""
        return self._data.get(key, default)
    
    def __contains__(self, key):
        """Support 'in' operator: 'key' in metadata"""
        return key in self._data
    
    def keys(self):
        """Return dictionary keys."""
        return self._data.keys()
    
    def items(self):
        """Return dictionary items."""
        return self._data.items()

    def pop(self, key, *args):
        """Dict-like pop: metadata.pop('key', default)"""
        return self._data.pop(key, *args)

    def __repr__(self):
        """String representation for debugging."""
        return f"Metadata({self._data})"
    
    def get_mapdrawer_bounds(self):
        """
        Convert bounds to MapDrawer format.
        
        Transforms rasterio-style bounds (left, bottom, right, top) to
        MapDrawer format (ulx, uly, lrx, lry) which is (minx, maxy, maxx, miny).
        
        Returns:
            tuple or None: (ulx, uly, lrx, lry) or None if bounds not available
        """
        if 'bounds' not in self._data:
            return None
        b = self._data['bounds']
        # rasterio: (left, bottom, right, top)
        # MapDrawer: (ulx, uly, lrx, lry) = (minx, maxy, maxx, miny)
        return (b[0], b[3], b[2], b[1])
    
    def to_dict(self):
        """
        Export to plain dict for JSON serialization.
        
        Returns:
            dict: Copy of internal data dictionary
        """
        return self._data.copy()
    
    @classmethod
    def from_dict(cls, data):
        """
        Create Metadata instance from dictionary.
        
        Args:
            data (dict): Dictionary with metadata fields
            
        Returns:
            Metadata: New instance with data
        """
        return cls(**data)
    
    @classmethod
    def from_rasterio(cls, src):
        """
        Extract metadata from rasterio dataset.
        
        Extracts CRS, bounds, and common TIFF tags for timestamp and satellite info.
        
        Args:
            src: Rasterio dataset handle
            
        Returns:
            Metadata: Instance populated with rasterio metadata
        """
        meta = cls()
        
        # Extract CRS
        if src.crs:
            meta['crs'] = src.crs.to_string()
        
        # Extract bounds (left, bottom, right, top)
        meta['bounds'] = src.bounds
        
        # Extract tags for timestamp
        tags = src.tags()
        for key in ['TIFFTAG_DATETIME', 'DATETIME', 'date_created', 'time_coverage_start']:
            if key in tags:
                meta['timestamp'] = tags[key]
                break
        
        # Extract satellite/platform info
        for key in ['platform', 'satellite', 'spacecraft', 'mission', 'TIFFTAG_IMAGEDESCRIPTION']:
            if key in tags:
                meta['satellite'] = tags[key]
                break

        # Extract band/channel info
        for key in ['band', 'band_id', 'channel', 'sensor_band']:
            if key in tags:
                meta['band'] = tags[key]
                break
        
        # Extract product info
        for key in ['product', 'product_name', 'algorithm']:
            if key in tags:
                meta['product'] = tags[key]
                break
        
        return meta
    
    @classmethod
    def from_json_file(cls, filepath):
        """
        Load metadata from JSON sidecar file.
        
        Args:
            filepath (str): Path to JSON file
            
        Returns:
            Metadata: Instance loaded from JSON
            
        Raises:
            FileNotFoundError: If file doesn't exist
            json.JSONDecodeError: If file is not valid JSON
        """
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Metadata file not found: {filepath}")
        
        with open(filepath, 'r') as f:
            data = json.load(f)
        return cls.from_dict(data)

    @classmethod
    def from_stac_item(cls, item, image_path=None):
        """
        Build Metadata from the STAC Item that `hpsv -j` writes.

        Fills 'crs', 'bounds', 'timestamp', 'satellite' and 'product'. The
        grid comes from the asset the image belongs to, never from the root
        'bbox': that one is the 4326 footprint (the limb curve), not the
        raster extent, and using it would misplace every overlay.

        Args:
            item (dict): Parsed STAC Item.
            image_path (str, optional): Image being drawn. Its basename picks
                the asset when the Item has several (hpsv -B writes two).

        Returns:
            Metadata: Instance with bounds as (left, bottom, right, top) in
            the asset's own CRS (metres on the fixed grid, degrees in 4326).

        Raises:
            ValueError: If the JSON is not a STAC Item, the asset cannot be
                chosen, or it declares no CRS or no grid.
        """
        if (not isinstance(item, dict) or item.get('type') != 'Feature'
                or 'stac_version' not in item):
            raise ValueError(
                "el JSON no es un Item de STAC. --metadata espera el Item que "
                "escribe 'hpsv -j'; el sidecar plano con 'crs' y 'bounds' en "
                "la raíz ya no se emite ni se lee.")

        props = item.get('properties') or {}
        assets = item.get('assets') or {}
        key, asset = cls._pick_stac_asset(assets, image_path)
        label = f"el activo '{key}' ({asset.get('href')})" if key else "el Item"

        # Con -B el Item lleva dos rásteres en rejillas distintas y el proj:*
        # de las propiedades sólo describe uno de ellos (el último escrito), así
        # que únicamente se le cree cuando no hay ambigüedad posible.
        unambiguous = len(assets) <= 1
        grid_sources = [asset, props] if unambiguous else [asset]

        transform = shape = crs = None
        for src in grid_sources:
            if transform is None and src.get('proj:transform') is not None:
                transform, shape = src['proj:transform'], src.get('proj:shape')
            if crs is None:
                if src.get('proj:wkt2'):
                    crs = src['proj:wkt2']
                elif src.get('proj:epsg'):
                    crs = f"EPSG:{src['proj:epsg']}"

        if crs is None:
            raise ValueError(
                f"{label} no declara CRS en el Item (ni proj:wkt2 ni proj:epsg)")
        if not transform or not shape:
            raise ValueError(
                f"{label} no declara proj:transform y proj:shape en el Item")

        # Orden de STAC, que no es el de GDAL: [a, b, c, d, e, f] con
        # x = a·col + b·fila + c  e  y = d·col + e·fila + f.
        a, b, c, d, e, f = transform
        if b or d:
            raise ValueError(f"{label} tiene una rejilla rotada, no soportada")
        height, width = shape
        x0, x1 = c, c + a * width
        y0, y1 = f, f + e * height

        meta = cls()
        meta['crs'] = crs
        meta['bounds'] = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        if props.get('datetime'):
            meta['timestamp'] = props['datetime']
        platform = props.get('platform')
        if platform:
            # Forma corta, la de los nombres de archivo y la de CIMSS o CIRA:
            # goes-19 → G19. Otras plataformas, en mayúsculas.
            m = re.fullmatch(r'goes-(\d+)', platform.strip().lower())
            meta['satellite'] = f"G{m.group(1)}" if m else platform.upper()
        if props.get('hpsv:product'):
            meta['product'] = props['hpsv:product']
        return meta

    @staticmethod
    def _pick_stac_asset(assets, image_path):
        """Return (key, asset) for the image, matching by href basename."""
        if image_path:
            name = os.path.basename(image_path)
            for key, asset in assets.items():
                if os.path.basename(asset.get('href', '')) == name:
                    return key, asset
        if len(assets) == 1:
            return next(iter(assets.items()))
        if not assets:
            return None, {}
        hrefs = ", ".join(sorted(a.get('href', '?') for a in assets.values()))
        wanted = f"ninguno se llama '{os.path.basename(image_path)}'" \
            if image_path else "no se indicó la imagen"
        raise ValueError(
            f"el Item describe varios activos ({hrefs}) y {wanted}")

    @classmethod
    def from_stac_item_file(cls, filepath, image_path=None):
        """
        Load a STAC Item from disk; see from_stac_item().

        Raises:
            FileNotFoundError: If file doesn't exist
            json.JSONDecodeError: If file is not valid JSON
            ValueError: As from_stac_item()
        """
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Metadata file not found: {filepath}")

        with open(filepath, 'r') as f:
            item = json.load(f)
        return cls.from_stac_item(item, image_path=image_path)

    def save_json(self, filepath):
        """
        Save metadata to JSON file.
        
        Args:
            filepath (str): Output path for JSON file
        """
        with open(filepath, 'w') as f:
            json.dump(self.to_dict(), f, indent=2)

    def enrich_from_filename(self, filename):
        """
        Fill missing metadata fields by parsing the file name.

        Only sets fields that are not already present (fallback logic).
        Detected fields: timestamp, satellite, sensor, band, product.

        Satellite tokens (prefix or substring):
            npp            → Suomi NPP
            noaa20 / j01 / n20   → NOAA-20  (nNN: como nombra HEAP sus NUCAPS)
            noaa21 / j02 / n21   → NOAA-21
            noaa22 / j03 / n22   → NOAA-22
            metopc         → Metop-C
            metopb         → Metop-B
            metopa         → Metop-A

        Sensor tokens (substring):
            viirs → VIIRS
            avhrr → AVHRR
            modis → MODIS
            abi   → ABI
            mhs   → MHS
            amsu  → AMSU-A
            omps  → OMPS

        Timestamp patterns (in order of priority):
            YYYYMMDD_HHMMSS  (e.g. 20260325_195149)
            YYYYjjjHHMM      (Julian day, e.g. 2026084195149)

        Band patterns:
            M01–M16, I01–I05, C01–C16, DNB, band01 …

        Product keywords (substring, case-insensitive, searched in full path):
            sst, true_color, cloud_phase, cloud_type,
            cld_temp_acha, cld_height_acha, cld_emiss_acha,
            flood, water, dnb, fire

        Args:
            filename (str): Path or basename of the file.

        Returns:
            self: For chaining.
        """
        basename = os.path.basename(filename)
        lower = basename.lower()
        lower_full = filename.lower()  # used for product matching (includes directory)

        # --- timestamp ---
        if 'timestamp' not in self:
            # Pattern 1: YYYYMMDD_HHMMSS
            m = re.search(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", basename)
            if m:
                try:
                    dt = datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S")
                    self['timestamp'] = dt.strftime("%Y:%m:%d %H:%M:%S")
                except ValueError:
                    pass

            # Pattern 2: VIIRS standard d{YYYYMMDD}_t{HHMMSST} (tenths of seconds)
            if 'timestamp' not in self:
                m = re.search(r"d(\d{8})_t(\d{6})\d", basename)
                if m:
                    date_str, time_str = m.groups()
                    try:
                        dt = datetime.strptime(date_str + time_str, "%Y%m%d%H%M%S")
                        self['timestamp'] = dt.strftime("%Y:%m:%d %H:%M:%S")
                    except ValueError:
                        pass

            # Pattern 3: YYYYjjjHHMM (Julian day)
            if 'timestamp' not in self:
                m = re.search(r"(\d{4})(\d{3})(\d{4})", basename)
                if m:
                    yyyy, jjj, hhmm = m.groups()
                    try:
                        dt = datetime.strptime(f"{yyyy}{jjj}{hhmm}", "%Y%j%H%M")
                        self['timestamp'] = dt.strftime("%Y:%m:%d %H:%M:%S")
                    except ValueError:
                        pass

        # --- satellite ---
        if 'satellite' not in self:
            if lower.startswith('npp') or '_npp_' in lower:
                self['satellite'] = 'Suomi NPP'
            elif 'noaa20' in lower or re.search(r'(?:^|[_.-])(?:j01|n20)(?:[_.-]|$)', lower):
                self['satellite'] = 'NOAA-20'
            elif 'noaa21' in lower or re.search(r'(?:^|[_.-])(?:j02|n21)(?:[_.-]|$)', lower):
                self['satellite'] = 'NOAA-21'
            elif 'noaa22' in lower or re.search(r'(?:^|[_.-])(?:j03|n22)(?:[_.-]|$)', lower):
                self['satellite'] = 'NOAA-22'
            elif 'metopc' in lower:
                self['satellite'] = 'Metop-C'
            elif 'metopb' in lower:
                self['satellite'] = 'Metop-B'
            elif 'metopa' in lower:
                self['satellite'] = 'Metop-A'

        # --- sensor ---
        if 'sensor' not in self:
            if 'viirs' in lower:
                self['sensor'] = 'VIIRS'
            elif 'avhrr' in lower:
                self['sensor'] = 'AVHRR'
            elif 'modis' in lower:
                self['sensor'] = 'MODIS'
            elif 'abi' in lower:
                self['sensor'] = 'ABI'
            elif 'mhs' in lower:
                self['sensor'] = 'MHS'
            elif 'amsu' in lower:
                self['sensor'] = 'AMSU-A'
            # Sondeos NUCAPS: Polar2Grid bautiza sus salidas con el par de
            # instrumentos, 'noaa21_atms-cris_Temperature_497mb_...'. Va antes que
            # los sueltos porque la recuperacion es de los dos juntos y etiquetar
            # solo uno seria falso.
            elif 'atms-cris' in lower or 'cris-atms' in lower:
                self['sensor'] = 'CrIS+ATMS'
            elif 'cris' in lower:
                self['sensor'] = 'CrIS'
            elif 'atms' in lower:
                self['sensor'] = 'ATMS'
            elif 'omps' in lower:
                self['sensor'] = 'OMPS'

        # --- band ---
        if 'band' not in self:
            m = re.search(r"(?:^|[_.])((?:M|I|C)\d{1,2}|DNB|band\d+)(?:[_.]|$)",
                          basename, re.IGNORECASE)
            if m:
                self['band'] = m.group(1).upper()

        # --- product + units ---
        # Each entry: (token, label, units_or_None)
        # Order matters: the first token found as a substring wins, so the
        # specific ones go before the generic (the four DNB algorithms before
        # plain 'dnb', or all four would come out labelled just "DNB").
        # The _surf variants of the RGB (surface reflectance, VIIRS LSR) need no
        # entry of their own: true_color_surf already matches true_color and
        # false_color_surf matches false_color.
        if 'product' not in self:
            product_map = [
                ('true_color',       'True Color',           None),
                ('false_color',      'Day Land Cloud Fire',  None),
                # AVHRR de METOP, con los nombres de Polar2Grid (lector
                # avhrr_l1b_aapp): metopc_avhrr_band4_bt_..., y el RGB que apila
                # geotiff2view, rgb_metopc_avhrr_band1_2_3a_vis_... Sin estas
                # entradas la regla de 'band' rotulaba el RGB como "BAND1" y dejaba
                # sin nada a 3a y 3b, que no son solo digitos. El RGB va primero:
                # su nombre contiene 'band1_', no 'band1_vis'.
                ('avhrr_band1_2_3a', 'RGB 1-2-3a',           None),
                ('avhrr_band1_vis',  'Band 1 (0.63 µm)',     '%'),
                ('avhrr_band2_vis',  'Band 2 (0.86 µm)',     '%'),
                ('avhrr_band3a_vis', 'Band 3A (1.6 µm)',     '%'),
                ('avhrr_band3b_bt',  'Band 3B (3.7 µm)',     'K'),
                ('avhrr_band4_bt',   'Band 4 (10.8 µm)',     'K'),
                ('avhrr_band5_bt',   'Band 5 (12.0 µm)',     'K'),
                ('sst',              'SST',                  'K'),
                ('cldtoptemp',       'Cloud Top Temp',       'K'),
                ('cld_temp_acha',    'Cloud Top Temp',       'K'),
                ('cldtophght',       'Cloud Top Height',     'm'),
                ('cld_height_acha',  'Cloud Top Height',     'm'),
                ('cldbasehght',      'Cloud Base Height',    'm'),
                # CldTopPres es la variable de JRR-CloudHeight (CSPP ATMOS); el
                # equivalente de GOES es el producto CTP de ABI, que se pinta con
                # la misma cld_top_press.cpt. Va aqui arriba, junto a los otros
                # 'cldtop*', y no estorba a 'cldtoptemp' porque ninguno de los
                # dos nombres contiene al otro.
                ('cldtoppres',       'Cloud Top Pressure',   'hPa'),
                ('cloudphase',       'Cloud Phase',          None),
                ('cloud_phase',      'Cloud Phase',          None),
                ('cloudtype',        'Cloud Type',           None),
                ('cloud_type',       'Cloud Type',           None),
                ('cloud_fraction',   'Cloud Fraction',       None),
                ('cld_emiss_acha',   'Cloud Emissivity',     None),
                ('aod550',           'AOD 550 nm',           None),
                ('ndvi',             'NDVI',                 None),
                ('evi',              'EVI',                  None),
                # Sondeos NUCAPS. Los niveles van uno por uno porque la etiqueta
                # tiene que decir de cual se trata: el nombre del archivo trae el
                # nivel real del producto (853/707/497 mb) y la etiqueta, el nivel
                # nominal con el que se habla de el (850/700/500 hPa).
                ('skin_temperature',  'Skin Temperature',    'K'),
                ('temperature_853mb', 'Temp 850 hPa',        'K'),
                ('temperature_707mb', 'Temp 700 hPa',        'K'),
                ('temperature_497mb', 'Temp 500 hPa',        'K'),
                ('surface_pressure',  'Surface Pressure',    'mb'),
                # Ozono total de OMPS (V8TOz de CSPP). El GeoTIFF lo escribe
                # omps_a_geotiff.py de la cadena polar con el nombre de la
                # variable del NetCDF, como haria Polar2Grid.
                ('columnamounto3',   'Total Ozone',          'DU'),
                # SO2 de OMPS (V8TOS de CSPP), con el lector omps_edr de
                # Polar2Grid 3.3: noaa21_omps_s_ColumnamountSO2_TRM_... De los
                # cuatro, la cadena publica solo TRM, la capa de 5-10 km, que es
                # la de la pluma del Popocatepetl (decidido el 2026-12-14). La
                # etiqueta dice la capa porque el numero depende de ella.
                ('columnamountso2_trm', 'SO2 (5-10 km)',     'DU'),
                # Microondas de ATMS, CSPP MiRS. Polar2Grid bautiza con el nombre
                # del producto del lector mirs: noaa21_atms_rain_rate_..., _tpw_,
                # _btemp_88v_. Cada canal lleva su frecuencia en la etiqueta porque
                # es lo que distingue una vista de otra.
                ('rain_rate',        'Rain Rate',            'mm/h'),
                ('_tpw_',            'Total Precipitable Water', 'mm'),
                ('btemp_88v',        '88 GHz',               'K'),
                ('btemp_165h',       'Convective Ice (165 GHz)', 'K'),
                ('topography',        'Topography',          'm'),
                ('flood',            'Flood',                None),
                ('water',            'Flood',                None),
                ('fire',             'Fire',                 None),
                ('adaptive_dnb',     'DNB Adaptive',         None),
                ('dynamic_dnb',      'DNB Dynamic',          None),
                ('histogram_dnb',    'DNB Histogram',        None),
                ('hncc_dnb',         'DNB HNCC',             None),
                ('dnb',              'DNB',                  None),
                # Respaldo para los otros 96 niveles de NUCAPS, que no se rinden
                # hoy pero que se pueden pedir con -p: mas vale "Temperature" sin
                # nivel que una vista sin nombre de producto. Va al final para no
                # ganarle a los de arriba, que si dicen el nivel.
                ('temperature',      'Temperature',          'K'),
            ]
            # Priority: basename first, then full path (directory) as fallback
            for token, label, units in product_map:
                if token in lower:
                    self['product'] = label
                    if units and 'units' not in self:
                        self['units'] = units
                    break
            if 'product' not in self:
                for token, label, units in product_map:
                    if token in lower_full:
                        self['product'] = label
                        if units and 'units' not in self:
                            self['units'] = units
                        break

        return self

    def format_timestamp(self, fmt="%Y/%m/%d %H:%MZ", include_satellite=True,
                         include_sensor=False, include_product=False):
        """
        Return a display string combining satellite/sensor/product info and the timestamp.

        Normalizes the stored timestamp from TIFF format (YYYY:MM:DD HH:MM:SS)
        or ISO format to the requested display format.

        Args:
            fmt (str): strftime format for the date portion.
            include_satellite (bool): Prepend satellite name if available.
            include_sensor (bool): Prepend sensor name if available.
            include_product (bool): Append product name if available.

        Returns:
            str or None: Formatted string, or None if nothing to show.
        """
        parts = []
        if include_satellite and 'satellite' in self:
            parts.append(self['satellite'])
        if include_sensor and 'sensor' in self:
            parts.append(self['sensor'])

        if 'timestamp' not in self:
            return " ".join(parts) if parts else None

        ts = self['timestamp']
        # Normalize TIFF standard format
        for parse_fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
                          "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%MZ"):
            try:
                dt = datetime.strptime(ts, parse_fmt)
                ts = dt.strftime(fmt)
                break
            except ValueError:
                continue

        if include_product:
            val = self.get('product') or self.get('band')
            if val:
                parts.append(val)
        parts.append(ts)
        return " ".join(parts)

    def _parse_ts(self, ts_str, fmt="%Y/%m/%d %H:%MZ"):
        """Normaliza un timestamp almacenado al formato de display solicitado."""
        for parse_fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
                          "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%MZ"):
            try:
                return datetime.strptime(ts_str, parse_fmt).strftime(fmt)
            except ValueError:
                continue
        return ts_str

    def format_timestamp_glm(self, fmt="%Y/%m/%d %H:%MZ", time_fmt="%H:%MZ"):
        """
        Produce una cadena unificada ABI/GLM para uso como título de imagen.

        Si existen 'glm_time_start' y 'glm_time_end' en los metadatos, combina
        la hora del ABI con el rango temporal del GLM en una sola línea:
            GOES-18  ABI C13 / GLM  2026/04/28 19:15Z – 19:30Z

        Si no hay datos GLM disponibles, delega en format_timestamp().

        Args:
            fmt (str): Formato para la fecha completa del ABI.
            time_fmt (str): Formato para las horas del rango GLM (sólo hora).

        Returns:
            str or None: Cadena de display, o None si no hay información suficiente.
        """
        glm_start = self.get('glm_time_start')
        glm_end = self.get('glm_time_end')

        if not glm_start:
            return self.format_timestamp(fmt=fmt, include_satellite=True,
                                         include_product=True)

        parts = []
        if 'satellite' in self:
            parts.append(self['satellite'])

        # Etiqueta GLM, con producto grillado (FED/MFA/TOE) si está disponible
        glm_product = self.get('glm_product')
        glm_label = f"GLM {glm_product}" if glm_product else "GLM"

        # Añadir banda/producto ABI si está disponible
        sensor_product = self.get('product') or self.get('band')
        if sensor_product:
            parts.append(f"ABI {sensor_product} / {glm_label}")
        else:
            parts.append(f"ABI / {glm_label}")

        # Fecha base del ABI
        if 'timestamp' in self:
            abi_date = self._parse_ts(self['timestamp'], fmt=fmt)
        else:
            abi_date = None

        # Rango horario GLM
        t0_str = self._parse_ts(glm_start, fmt=time_fmt)
        t1_str = self._parse_ts(glm_end, fmt=time_fmt)

        if abi_date:
            if t0_str != t1_str:
                parts.append(f"{abi_date}  {t0_str} – {t1_str}")
            else:
                parts.append(abi_date)
        elif t0_str != t1_str:
            parts.append(f"{t0_str} – {t1_str}")
        else:
            parts.append(t0_str)

        return "  ".join(parts)

