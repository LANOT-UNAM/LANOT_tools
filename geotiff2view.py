#! /usr/bin/env python3
# -*- coding: utf-8 -*-
"""
geotiff2viewer - Herramienta para crear vistas a partir de datos en formato GeoTiff.

Genera vistas en niveles de grises, con paleta o RGB, dependiendo del tipo de datos.
Usando mapdrawer puede sobreponer capas vectoriales (costas, fronteras), logos, timestamps y leyendas
sobre imágenes.

Autor: Alejandro Aguilar Sierra
LANOT - Laboratorio Nacional de Observación de la Tierra
"""

import os
import sys
import argparse
import json
from PIL import Image, ImageDraw, ImageFont, ImageOps
import numpy as np
import math
import re
from datetime import datetime

from colorpalettetable import ColorPaletteTable
from metadata import Metadata
try:
    from mapdrawer import (MapDrawer, make_south_room, calculate_size, layer_width,
                           pil_resample, RESAMPLE_CHOICES)
except ImportError as e:
    # Fallback si el nombre del archivo o path varía
    try:
        import MapDrawer as md
        MapDrawer = md.MapDrawer
        make_south_room = md.make_south_room
        calculate_size = md.calculate_size
        layer_width = md.layer_width
        pil_resample = md.pil_resample
        RESAMPLE_CHOICES = md.RESAMPLE_CHOICES
    except ImportError:
        # Si falla, mostramos el error original
        print(f"Advertencia: No se pudo importar MapDrawer. Detalle: {e}\n(Se omitirán las decoraciones de mapa)", file=sys.stderr)

        def make_south_room(img, metadata, lat_south, compress=False, n_idx=None, resample='auto'):
            """Sin MapDrawer no hay colorbar para la que hacer espacio: no-op."""
            return img, metadata

        RESAMPLE_CHOICES = ('auto', 'nearest', 'bilinear', 'cubic', 'lanczos', 'average')

        def pil_resample(name='auto', mode=None, auto='lanczos'):
            if mode == 'P':
                return Image.Resampling.NEAREST
            name = auto if name in (None, 'auto') else name
            return {'nearest': Image.Resampling.NEAREST, 'bilinear': Image.Resampling.BILINEAR,
                    'cubic': Image.Resampling.BICUBIC, 'lanczos': Image.Resampling.LANCZOS,
                    'average': Image.Resampling.BOX}[name]

# Intentamos importar rasterio para lectura avanzada de GeoTIFF
try:
    import rasterio
    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False

VERBOSE = False

# Directorio global de paletas (instalación estándar). LANOT_DIR sustituye
# a /usr/local/share/lanot, igual que en mapdrawer.
GLOBAL_CPT_DIR = os.path.join(os.environ.get("LANOT_DIR") or "/usr/local/share/lanot",
                              "colortables")

# Código de salida para "el GeoTIFF no tiene un solo píxel válido, no escribí
# nada". No es un fallo: hay productos que legítimamente salen vacíos en una
# pasada, y una imagen en negro es peor que ninguna porque se publica y se cuenta
# como buena. Se reserva el 3 porque argparse ya usa el 2 para errores de uso y
# el 1 queda para los fallos de verdad.
SIN_DATOS_VALIDOS = 3

def debug_msg(msg):
    if VERBOSE:
        print(f"[DEBUG] {msg}", file=sys.stderr)

def normalize_band(band, nodata_val=None, percentiles=None):
    """Normaliza una banda numpy a 0-255 (uint8) y devuelve máscara de nodata.

    Por omisión estira linealmente entre el mínimo y el máximo del dato válido.
    Eso solo es correcto cuando la distribución llena su propio rango; con una
    cola larga, un puñado de píxeles extremos se lleva toda la escala y el resto
    de la imagen queda en negro.

    Con percentiles=(lo, hi) el estirado se hace entre esos dos percentiles y lo
    que queda fuera se satura. Es lo que necesitan los productos DNB de
    Polar2Grid: en la pasada nocturna del 2026-08-14, dynamic_dnb tenía mediana
    0.30 y máximo 66.9, y hncc_dnb mediana 0.023 y máximo 261, así que con
    min-max sus medianas caían en los niveles 1 y 0.1 de 255 — imágenes negras.
    Con recorte al 1-99 % los dos revelan luces de ciudad y estructura de nubes.
    """
    data = band.astype(float)
    # Dentro del guardia a propósito: la f-string se evalúa antes de la llamada,
    # así que sin él np.nanmin/np.nanmax recorren el arreglo completo aunque no
    # se vaya a imprimir. Ver la misma nota en load_geotiff().
    if VERBOSE:
        debug_msg(f"Normalizando float mínimo {np.nanmin(data)} y máximo {np.nanmax(data)}.")
    mask = np.zeros(data.shape, dtype=bool)
    
    # Detectar NaNs
    if np.issubdtype(band.dtype, np.floating):
        mask |= np.isnan(band)
        
    # Detectar nodata explícito
    if nodata_val is not None:
        if np.issubdtype(band.dtype, np.floating):
            mask |= np.isclose(data, nodata_val)
        else:
            mask |= (data == nodata_val)
    
    # Calcular min/max solo con datos válidos
    valid_data = data[~mask]
    
    if valid_data.size == 0:
        return np.zeros(data.shape, dtype=np.uint8), mask
        
    if percentiles is not None:
        lo, hi = percentiles
        min_val, max_val = np.percentile(valid_data, [lo, hi])
        debug_msg(f"Normalizando banda por percentiles {lo}-{hi}: "
                  f"min={min_val}, max={max_val} "
                  f"(el dato va de {np.min(valid_data)} a {np.max(valid_data)})")
    else:
        min_val = np.min(valid_data)
        max_val = np.max(valid_data)
        debug_msg(f"Normalizando banda: min={min_val}, max={max_val}")

    # Rellenar nodata con min_val para que al normalizar sea 0 (Negro)
    data[mask] = min_val

    if max_val == min_val:
        return np.zeros(data.shape, dtype=np.uint8), mask

    # Escalar. El clip solo muerde con percentiles; sin ellos min/max ya acotan.
    norm = np.clip((data - min_val) / (max_val - min_val), 0.0, 1.0)
    return (norm * 255).astype(np.uint8), mask

def load_geotiff(filepath, n_idx=None, f_idx=None, offset=0, scale_factor=1.0, raw_values=False, transparent_nodata=False, is_normalized=False, autoscale_vals=None, percentiles=None):
    """Lee un GeoTIFF y devuelve una imagen PIL."""
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"Archivo no encontrado: {filepath}")

    metadata = Metadata()
    if HAS_RASTERIO:
        debug_msg(f"Abriendo con rasterio: {filepath}")
        with rasterio.open(filepath) as src:
            debug_msg(f"Metadatos: {src.meta}")
            
            # Extraer metadatos usando Metadata.from_rasterio()
            metadata = Metadata.from_rasterio(src)
            debug_msg(f"Tags disponibles: {list(src.tags().keys())}")

            # Leer datos (bands, h, w)
            data = src.read()
            if raw_values:
                # Modo raw: preservar valores para uso con paleta
                # Asumimos banda única o tomamos la primera
                band = data[0]
                
                # Detectar scale/offset del TIFF para conversión a valores físicos
                tiff_scale = 1.0
                tiff_offset = 0.0
                
                if src.scales and src.scales[0] is not None:
                    tiff_scale = src.scales[0]
                if src.offsets and src.offsets[0] is not None:
                    tiff_offset = src.offsets[0]
                
                # Fallback a tags si no están en propiedades estándar
                if tiff_scale == 1.0 and tiff_offset == 0.0:
                    tags = src.tags()
                    if 'scale' in tags:
                        try: tiff_scale = float(tags['scale'])
                        except: pass
                    if 'offset' in tags:
                        try: tiff_offset = float(tags['offset'])
                        except: pass
                
                is_scaled = (tiff_scale != 1.0 or tiff_offset != 0.0)
                if is_scaled:
                    debug_msg(f"Aplicando escala TIFF: {tiff_scale} y offset: {tiff_offset}")

                # Manejo de NoData / NaN
                mask = None
                
                # Si es float o tiene escala, procesamos como float (valores físicos)
                if np.issubdtype(band.dtype, np.floating) or is_scaled:
                    band_float = band.astype(float)
                    
                    # Determinar máscara de nodata sobre valores crudos
                    if src.nodata is not None:
                        if np.issubdtype(band.dtype, np.floating):
                            mask = np.isclose(band, src.nodata) | np.isnan(band)
                        else:
                            mask = (band == src.nodata)
                    else:
                        if np.issubdtype(band.dtype, np.floating):
                            mask = np.isnan(band)
                        else:
                            mask = np.zeros(band.shape, dtype=bool)

                    # Aplicar escala si existe
                    if is_scaled:
                        # Ponemos NaN en nodata para evitar cálculos erróneos
                        band_float[mask] = np.nan
                        band_phys = band_float * tiff_scale + tiff_offset
                    else:
                        band_phys = band_float
                    
                    # Definir límite superior para no invadir N o F si existen
                    upper_limit = 255
                    if n_idx is not None and n_idx == 255:
                        upper_limit = 254
                    if f_idx is not None and f_idx <= upper_limit:
                        upper_limit = f_idx - 1

                    if autoscale_vals is not None:
                        cpt_min, cpt_max = autoscale_vals
                        debug_msg(f"Auto-escalando datos normalizados (0-1) al rango {cpt_min}-{cpt_max}")
                        scaled_data = band_phys * (cpt_max - cpt_min) + cpt_min
                        data_shifted = np.nan_to_num(scaled_data) - offset
                        img_data = np.clip(data_shifted, 0, upper_limit).astype(np.uint8)
                    # Si el offset es 0 y los datos son float, se asume que son
                    # datos normalizados (0-1) que deben ser escalados a la paleta.
                    elif offset == 0 and is_normalized:
                        debug_msg(f"Escalando datos float (0-1) al rango de la paleta (0-{upper_limit})")
                        # Clip para seguridad, escalar y convertir a entero
                        scaled_data = np.clip(band_phys, 0.0, 1.0) * upper_limit
                        img_data = np.nan_to_num(scaled_data, nan=n_idx if n_idx is not None else 0).astype(np.uint8)
                    else:
                        # Lógica original para datos float que no son 0-1 (ej. Kelvin)
                        data_shifted = (np.nan_to_num(band_phys) - offset) * scale_factor
                        img_data = np.clip(data_shifted, 0, upper_limit).astype(np.uint8)

                else:
                    # Lógica similar para enteros SIN escala. Con uint8 y
                    # offset 0 el resultado es la banda misma; el camino
                    # general pasa por int64 (8 bytes/píxel: 0.27 s contra
                    # 0.01 s en un 10000×6000).
                    if band.dtype == np.uint8 and offset == 0:
                        img_data = band.copy()
                    else:
                        data_shifted = band.astype(int) - offset
                        img_data = np.clip(data_shifted, 0, 255).astype(np.uint8)
                    if src.nodata is not None:
                        mask = (band == src.nodata)
                
                if n_idx is not None and mask is not None:
                    img_data[mask] = n_idx

                # Sin un solo píxel válido no hay imagen que hacer: se marca aquí
                # y main() decide. Antes se pintaba todo del color de nodata y
                # salía un JPG en negro que la cadena contaba como producto.
                if mask is not None and mask.all():
                    metadata['sin_datos_validos'] = True

                # El cálculo va dentro del guardia: la f-string se arma ANTES de
                # llamar a debug_msg(), así que sin él se recorre el arreglo
                # completo aunque no se vaya a imprimir nada.
                if VERBOSE:
                    debug_msg(f"Mínimo {np.nanmin(data)} y máximo {np.nanmax(data)} de la banda (crudo).")

                return Image.fromarray(img_data, 'L'), metadata
            
            # Si ya es uint8, usar directamente
            if data.dtype == 'uint8':
                if src.count >= 3:
                    return Image.fromarray(np.dstack(data[:3]), 'RGB'), metadata
                else:
                    return Image.fromarray(data[0], 'L'), metadata
            
            # Normalizar si es float/int16
            if src.count >= 3:
                r, m_r = normalize_band(data[0], src.nodata, percentiles)
                g, m_g = normalize_band(data[1], src.nodata, percentiles)
                b, m_b = normalize_band(data[2], src.nodata, percentiles)
                img = Image.fromarray(np.dstack((r, g, b)), 'RGB')
                
                mask = m_r | m_g | m_b
                metadata['nodata_mask'] = mask
                if mask.all():
                    metadata['sin_datos_validos'] = True

                if transparent_nodata:
                    # Combinar máscaras: si cualquiera es nodata, es transparente? 
                    # O solo si todos? Usualmente si todos. Asumamos unión por seguridad visual.
                    alpha = (~mask * 255).astype(np.uint8)
                    img.putalpha(Image.fromarray(alpha, 'L'))
                return img, metadata
            else:
                norm_data, mask = normalize_band(data[0], src.nodata, percentiles)
                metadata['nodata_mask'] = mask
                if mask.all():
                    metadata['sin_datos_validos'] = True
                img = Image.fromarray(norm_data, 'L')
                if transparent_nodata:
                    alpha = (~mask * 255).astype(np.uint8)
                    img.putalpha(Image.fromarray(alpha, 'L'))
                return img, metadata
    else:
        debug_msg("Rasterio no disponible, usando PIL.")
        print("Advertencia: rasterio no instalado. Usando PIL (funcionalidad limitada).", file=sys.stderr)
        img = Image.open(filepath)

        # PIL no puede guardar modo 'F' (float) como PNG. Debemos convertir.
        # También si es modo 'I' (16bit) y queremos aplicar paleta (raw_values), necesitamos convertir a 'L'.
        if img.mode == 'F' or (raw_values and img.mode.startswith('I')):
            arr = np.array(img)
            if raw_values:
                # Modo raw: intentar preservar valores enteros aplicando offset
                # Similar a la lógica de rasterio
                if autoscale_vals is not None:
                    cpt_min, cpt_max = autoscale_vals
                    arr_float = arr.astype(float)
                    scaled_data = arr_float * (cpt_max - cpt_min) + cpt_min
                    data_shifted = (np.nan_to_num(scaled_data) - offset) * scale_factor
                else:
                    data_shifted = (np.nan_to_num(arr) - offset) * scale_factor

                upper_limit = 255
                if n_idx is not None and n_idx == 255:
                    upper_limit = 254
                if f_idx is not None and f_idx <= upper_limit:
                    upper_limit = f_idx - 1

                img_data = np.clip(data_shifted, 0, upper_limit).astype(np.uint8)
                return Image.fromarray(img_data, 'L'), metadata
            else:
                # Modo visualización: normalizar a 0-255
                norm_data, _ = normalize_band(arr, percentiles=percentiles)
                metadata['nodata_mask'] = mask
                return Image.fromarray(norm_data, 'L'), metadata

        return img, metadata


def nombre_para_metadatos(entrada, input_files, base_name):
    """Nombre del que se sacan satélite, sensor y producto para el rótulo.

    Con un archivo, la entrada tal cual (con directorio: product_map también
    mira la ruta). Con tres, el nombre del compuesto que ya se armó para la
    salida (rgb_metopc_avhrr_band1_2_3a_vis_…): el de un canal suelto
    describe ese canal, no el RGB, y desde que product_map conoce las bandas
    de AVHRR el RGB 1-2-3a salía rotulado con la banda 3A, que es la última
    de la lista.
    """
    return base_name if len(input_files) > 1 else entrada

def main():
    global VERBOSE
    parser = argparse.ArgumentParser(
        description="Convierte GeoTIFF a imagen visible.",
        epilog="Códigos de salida: 0 imagen generada; "
               f"{SIN_DATOS_VALIDOS} el GeoTIFF no tenía un solo píxel válido y "
               "no se escribió nada (no es un fallo: hay productos que salen "
               "vacíos en una pasada); 1 error; 2 error de uso.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", help="Archivo GeoTIFF de entrada")
    parser.add_argument("--output", "-o", help="Archivo de salida")
    parser.add_argument("--cpt", "-p", help="Archivo de paleta de colores (CPT)")
    parser.add_argument("--alpha", "-a", action="store_true", help="Hacer transparente el valor Nodata")
    parser.add_argument("--backcolor", "-b", action="store_true", help="Usar color B (Background) para Nodata")
    parser.add_argument("--invert", "-i", action="store_true", help="Invertir colores (blanco/negro o paleta)")
    parser.add_argument("--scale", "-s", type=float, help="Factor de escala para redimensionar la imagen (ej. 0.5)")
    parser.add_argument("--resample", choices=RESAMPLE_CHOICES, default="auto",
                        help="Filtro para --scale y --lat-south --compress. 'auto' (por omisión): nearest con "
                             "--cpt (no mezcla índices de la paleta), lanczos sin ella.")
    parser.add_argument("--layer", action="append", help="Capa a dibujar: NOMBRE:COLOR:GROSOR. GROSOR < 1 es fracción del ancho, "
                             ">= 1 píxeles, N%% porcentaje (ej. COASTLINE:blue:0.0005)")
    parser.add_argument("--logo-pos", type=int, choices=[0, 1, 2, 3], help="Posición del logo (0-3)")
    parser.add_argument("--logo-size", default="128", help="Tamaño del logo: fracción del ancho si es < 1, píxeles si es >= 1, o porcentaje (N%%)")
    parser.add_argument("--timestamp", help="Texto de la fecha/hora a mostrar.")
    parser.add_argument("--timestamp-pos", type=int, choices=[0, 1, 2, 3], help="Posición de la fecha (0-3).")
    parser.add_argument("--font-size", help="Tamaño de fuente: fracción del ancho si es < 1, píxeles si es >= 1, o porcentaje (N%%)")
    parser.add_argument("--font-color", default="yellow", help="Color de la fuente del timestamp")
    # Misma bandera que mapdrawer, que la tiene desde antes: aquí faltaba el paso
    # por la CLI, aunque draw_fecha ya sabía dibujar el fondo.
    parser.add_argument("--font-bg", default=None,
                        help="Color de fondo semitransparente detrás de la fecha (ej. 'black'). "
                             "Por defecto no se dibuja fondo.")
    # Igual que en mapdrawer: draw_legend acepta text_pos desde antes, pero aquí
    # no había forma de pedirlo, así que la barra salía siempre con los números
    # DEBAJO. Es lo que impedía poner la fecha abajo a la izquierda como en las
    # vistas de GOES, donde 'middle' libera el pie de la imagen.
    parser.add_argument("--colorbar-text-pos", choices=['below', 'middle', 'above'],
                        default='below',
                        help="Dónde van los números de la barra de color: 'below' (por "
                             "omisión), 'middle' o 'above'.")
    parser.add_argument("--legend-pos", type=int, choices=[0, 1, 2, 3], help="Posición de la leyenda (0-3)")
    parser.add_argument("--jpeg", "-j", action="store_true", help="Guardar salida en formato JPEG (por defecto PNG)")
    parser.add_argument("--save-metadata", help="Guardar metadatos (CRS, bounds, timestamp) en un archivo JSON.")
    parser.add_argument("--stac", nargs='?', const=True, metavar="RUTA",
                        help="Escribir un Item de STAC de la imagen de salida. Sin RUTA va junto a la "
                             "imagen como <id>.json; RUTA puede ser un archivo o un directorio.")
    parser.add_argument("--verbose", "-v", action="store_true", help="Mostrar mensajes de depuración")
    parser.add_argument("--autoscale", action="store_true", help="Forzar escalado de datos normalizados (0-1) al rango de la paleta.")
    parser.add_argument("--percentiles", metavar="LO,HI",
                        help="Sin paleta: estirar a 0-255 entre esos dos percentiles (p. ej. 1,99) "
                             "en vez de entre el mínimo y el máximo. Para datos con cola larga, "
                             "donde unos pocos píxeles extremos dejan el resto en negro (DNB).")
    parser.add_argument("--clip", help="Recortar imagen a límites: ULX,ULY,LRX,LRY (separados por coma) o nombre de región")
    parser.add_argument("--lat-south", type=float, metavar="LAT",
                        help="Latitud límite sur: crea espacio vacío debajo de esa latitud para la barra de color. "
                             "Solo actúa si hay paleta CPT y el borde sur de los datos está al norte de LAT.")
    parser.add_argument("--compress", action="store_true",
                        help="Con --lat-south: comprime los datos en lugar de desplazarlos (preserva el norte exacto).")

    args = parser.parse_args()
    VERBOSE = args.verbose
    
    default_ext = ".jpg" if args.jpeg else ".png"

    # Manejo de input múltiple (separado por comas)
    input_files = [x.strip() for x in args.input.split(',')]
    primary_input = input_files[0]

    # Determinar nombre base para el archivo de salida
    if len(input_files) > 1:
        # Concatenar nombres de archivos para reflejar composición, pero solo las diferencias
        names = [os.path.splitext(os.path.basename(f))[0] for f in input_files]
        prefix = os.path.commonprefix(names)
        
        # Calcular sufijo sobre lo que queda después del prefijo
        remainders = [n[len(prefix):] for n in names]
        suffix = ""
        if remainders and all(remainders):
            reversed_rem = [r[::-1] for r in remainders]
            suffix = os.path.commonprefix(reversed_rem)[::-1]
            
        diffs = [n[len(prefix) : len(n)-len(suffix)] for n in names]
        middle = "_".join([d for d in diffs if d])
        base_name = f"rgb_{prefix}{middle}{suffix}"
    else:
        base_name = os.path.splitext(os.path.basename(primary_input))[0]

    if args.output:
        # Si es un directorio (existente o termina en /), construir ruta con nombre de entrada
        if os.path.isdir(args.output) or args.output.endswith(os.sep):
            output_path = os.path.join(args.output, f"{base_name}{default_ext}")
        else:
            output_path = args.output
    else:
        output_path = f"{base_name}{default_ext}"
    
    cpt_obj = None
    palette = None
    n_idx = None
    f_idx = None
    offset = 0
    scale_factor = 1.0
    max_idx = None
    is_normalized = False
    autoscale_vals = None

    percentiles = None
    if args.percentiles:
        try:
            lo, hi = [float(x) for x in args.percentiles.split(',')]
        except ValueError:
            print(f"Error: --percentiles espera dos números separados por coma, "
                  f"no '{args.percentiles}'", file=sys.stderr)
            sys.exit(1)
        if not (0 <= lo < hi <= 100):
            print(f"Error: --percentiles necesita 0 <= LO < HI <= 100, "
                  f"se recibió {lo},{hi}", file=sys.stderr)
            sys.exit(1)
        percentiles = (lo, hi)
        if args.cpt:
            # Con paleta el rango lo fija el CPT, no los datos: estirar por
            # percentiles rompería la correspondencia con la barra de color.
            print("Advertencia: --percentiles se ignora cuando hay paleta (-p); "
                  "el rango lo define el CPT.", file=sys.stderr)
            percentiles = None

    if args.cpt:
        cpt_path = args.cpt
        # Si no existe localmente, buscar en directorio global
        if not os.path.exists(cpt_path):
            global_path = os.path.join(GLOBAL_CPT_DIR, os.path.basename(cpt_path))
            if os.path.exists(global_path):
                cpt_path = global_path

        cpt_obj = ColorPaletteTable(cpt_path, use_b_for_n=args.backcolor, force_n=args.alpha)
        palette = cpt_obj.get_pil_palette()
        n_idx = cpt_obj.n_idx
        f_idx = cpt_obj.f_idx
        offset = cpt_obj.offset
        scale_factor = getattr(cpt_obj, 'scale_factor', 1.0)
        is_normalized = cpt_obj.is_normalized
        debug_msg(f"Labels: {cpt_obj.labels}")
        if palette:
            max_idx = int((cpt_obj.max_val - offset) * scale_factor)
            
        if args.autoscale:
            autoscale_vals = (cpt_obj.min_val, cpt_obj.max_val)

    if len(input_files) == 3:
        print(f"Modo RGB: Procesando 3 archivos...")
        # Resolver rutas relativas al primer archivo
        base_dir = os.path.dirname(primary_input)
        resolved_files = [primary_input]
        for f in input_files[1:]:
            if not os.path.isabs(f) and not os.path.exists(f):
                resolved_files.append(os.path.join(base_dir, os.path.basename(f)))
            else:
                resolved_files.append(f)
        
        channels = []
        metadata = None
        masks = []
        
        for idx, fpath in enumerate(resolved_files):
            print(f"  Cargando canal {['R','G','B'][idx]}: {fpath}")
            # Cargar normalizado (0-255) ignorando paleta
            ch_img, ch_meta = load_geotiff(fpath, offset=offset, scale_factor=scale_factor, raw_values=False, transparent_nodata=False, is_normalized=is_normalized, percentiles=percentiles)
            
            if ch_img.mode != 'L':
                ch_img = ch_img.convert('L')
            
            channels.append(ch_img)
            if metadata is None:
                metadata = ch_meta
            
            if 'nodata_mask' in ch_meta:
                masks.append(ch_meta['nodata_mask'])
        
        img = Image.merge('RGB', tuple(channels))
        
        if args.alpha and masks:
            # Combinar máscaras (Unión de nodata): si falta dato en algún canal, es transparente
            final_mask = masks[0]
            for m in masks[1:]:
                if m.shape == final_mask.shape:
                    final_mask = final_mask | m
            alpha = (~final_mask * 255).astype(np.uint8)
            img.putalpha(Image.fromarray(alpha, 'L'))
    else:
        print(f"Procesando {args.input}...")
        img, metadata = load_geotiff(args.input, n_idx=n_idx, f_idx=f_idx, offset=offset, scale_factor=scale_factor, raw_values=(palette is not None), transparent_nodata=args.alpha, is_normalized=is_normalized, autoscale_vals=autoscale_vals, percentiles=percentiles)

    # Si no hubo un solo píxel válido, no se escribe nada: ni la imagen ni el
    # JSON de metadatos. Se sale con SIN_DATOS_VALIDOS para que quien invoque
    # pueda distinguirlo de un fallo, y el mensaje va a stderr sin depender de
    # -v porque es la única señal de que el producto se quedó sin vista.
    # (En la composición RGB de tres archivos la marca es la del primer canal.)
    if metadata is not None and metadata.get('sin_datos_validos'):
        print(f"Sin datos válidos en {args.input}: no se genera imagen.",
              file=sys.stderr)
        sys.exit(SIN_DATOS_VALIDOS)

    # Filtro de escalamiento. Con paleta la imagen es 'L' con índices de la
    # CPT (aún no 'P'): interpolarlos produce índices que no son vecinos en
    # color, así que 'auto' es nearest.
    if args.resample == 'auto':
        resample_name = 'nearest' if palette else 'lanczos'
    else:
        resample_name = args.resample
        if palette and resample_name != 'nearest' and (args.scale or (args.compress and args.lat_south is not None)):
            print(f"Advertencia: --resample {resample_name} con --cpt interpola índices de la "
                  "paleta y puede inventar colores; 'nearest' los conserva.", file=sys.stderr)

    # Rejilla de entrada para la huella de --stac, antes de que --lat-south
    # le añada filas vacías al sur.
    stac_input_grid = None
    if args.stac and metadata.get('crs') and metadata.get('bounds') is not None:
        stac_input_grid = (metadata['crs'], tuple(metadata['bounds']))

    # Desplazar/comprimir imagen para crear espacio sur para colorbar
    if args.lat_south is not None and cpt_obj is not None:
        img, metadata = make_south_room(img, metadata, args.lat_south,
                                        compress=args.compress, n_idx=n_idx,
                                        resample=resample_name)

    # Guardar metadatos externos si se solicita
    if args.save_metadata:
        # Agregar units si existe en CPT
        if cpt_obj and getattr(cpt_obj, 'units', None):
            metadata['units'] = cpt_obj.units
            
        try:
            metadata.save_json(args.save_metadata)
            if VERBOSE:
                print(f"Metadatos guardados en {args.save_metadata}")
        except Exception as e:
            print(f"Error guardando metadatos: {e}", file=sys.stderr)

    if args.invert:
        if palette and img.mode == 'L':
            debug_msg("Invirtiendo paleta...")
            # Calcular límite de datos para no tocar N/F
            limit = 255
            if n_idx is not None and n_idx == 255: limit = 254
            if f_idx is not None and f_idx <= limit: limit = f_idx - 1
            if max_idx is not None: limit = min(limit, max_idx)
            
            if limit >= 0:
                num_colors = limit + 1
                # Extraer segmento de datos
                segment = palette[0 : num_colors*3]
                # Revertir tripletas RGB
                triplets = [segment[i:i+3] for i in range(0, len(segment), 3)]
                triplets.reverse()
                reversed_segment = [val for t in triplets for val in t]
                # Aplicar
                palette[0 : num_colors*3] = reversed_segment
        else:
            debug_msg("Invirtiendo imagen...")
            # Invertir píxeles (blanco <-> negro), preservando alpha si existe
            if img.mode in ('RGBA', 'LA'):
                bands = img.split()
                # Invertir canales de color (todos menos el último alpha)
                inverted_bands = [ImageOps.invert(b) for b in bands[:-1]]
                inverted_bands.append(bands[-1])
                img = Image.merge(img.mode, tuple(inverted_bands))
            else:
                img = ImageOps.invert(img)
                # Si no hay alpha, restaurar el fondo negro usando la máscara
                if 'nodata_mask' in metadata:
                    mask = metadata['nodata_mask']
                    mask_img = Image.fromarray((mask * 255).astype(np.uint8), 'L')
                    if img.mode == 'RGB':
                        img.paste((0, 0, 0), mask=mask_img)
                    else:
                        img.paste(0, mask=mask_img)

    if args.scale:
        if args.scale <= 0:
            print("Error: El factor de escala debe ser mayor que 0.", file=sys.stderr)
            sys.exit(1)
        new_w = max(1, int(img.width * args.scale))
        new_h = max(1, int(img.height * args.scale))
        debug_msg(f"Escalando imagen de {img.size} a {(new_w, new_h)} (Factor: {args.scale})")
        img = img.resize((new_w, new_h), resample=pil_resample(resample_name, img.mode))

    uses_mapdrawer = (args.logo_pos is not None or args.layer or args.timestamp_pos is not None
                       or args.timestamp or args.legend_pos is not None or args.clip)

    if palette:
        if img.mode == 'L':
            img.putpalette(palette)

            if args.alpha and n_idx is not None:
                img.info['transparency'] = n_idx

            # Si no habrá MapDrawer, dibujar el colorbar ahora (en modo paleta).
            # Si hay MapDrawer, se dibuja DESPUÉS para no interferir con la georreferencia.
            if not uses_mapdrawer:
                barsz = img.height // 20
                cpt_obj.draw_legend(ImageDraw.Draw(img), 0, img.height - 2*barsz, img.width, barsz,
                                    font_size=barsz//2, text_pos=args.colorbar_text_pos)
        else:
            print("Advertencia: La imagen no es de un solo canal (L), se ignora la paleta.", file=sys.stderr)

    # Integración con MapDrawer (Capas y Logo)
    mapper = None
    if uses_mapdrawer:
        # MapDrawer requiere un modo de color directo (RGB/RGBA) para dibujar elementos con colores arbitrarios (capas, logos, texto).
        if img.mode == 'L' or img.mode == 'P':
            debug_msg("Convirtiendo imagen a RGB/RGBA para MapDrawer")
            mode = 'RGBA' if args.alpha else 'RGB'
            img = img.convert(mode)

        if 'MapDrawer' in globals():
            try:
                # Configurar CRS si está disponible
                target_crs = metadata.get('crs')
                mapper = MapDrawer(target_crs=target_crs)
                mapper.set_image(img)
                
                # Configurar Bounds si están disponibles
                bounds = metadata.get_mapdrawer_bounds()
                if bounds:
                    debug_msg(f"Bounds geográficos: {bounds}")
                    mapper.set_bounds(*bounds)

                # Recorte (Clip)
                if args.clip:
                    if ',' in args.clip:
                        try:
                            c_vals = [float(x) for x in args.clip.split(',')]
                            if len(c_vals) == 4:
                                mapper.crop(*c_vals)
                            else:
                                print("Error: --clip requiere 4 valores: ULX,ULY,LRX,LRY", file=sys.stderr)
                        except ValueError:
                            print("Error: Formato de --clip inválido. Use números separados por coma.", file=sys.stderr)
                    else:
                        # Intentar buscar por nombre de región
                        bounds = mapper.get_region_bounds(args.clip)
                        if bounds:
                            debug_msg(f"Recortando a región '{args.clip}': {bounds}")
                            mapper.crop(*bounds)
                        else:
                            print(f"Error: Región de recorte '{args.clip}' no encontrada.", file=sys.stderr)

                # Dibujar Capas
                if args.layer:
                    for layer_def in args.layer:
                        parts = layer_def.split(':')
                        name = parts[0]
                        color = parts[1] if len(parts) > 1 else 'yellow'
                        width = layer_width(parts[2] if len(parts) > 2 else None,
                                            mapper.image.width, name=f"--layer {layer_def}")
                        
                        if name.startswith('grid'):
                            try:
                                interval = int(name.replace('grid', ''))
                            except ValueError:
                                interval = 10
                            
                            labels = False
                            if len(parts) > 3 and parts[3].lower() in ('labels', 'label', 'l'):
                                labels = True
                            debug_msg(f"Dibujando grilla {interval} con color {color}, grosor {width}, labels={labels}")
                            mapper.draw_grid(interval=interval, color=color, width=width, labels=labels)
                        else:
                            debug_msg(f"Dibujando capa {name} con color {color} y grosor {width}")
                            mapper.draw_layer(name, color=color, width=width)

                # Dibujar Logo
                if args.logo_pos is not None:
                    lsize = calculate_size(args.logo_size, img.width, 128)
                    debug_msg(f"Dibujando logo tamaño: {lsize} en posición {args.logo_pos}")
                    mapper.draw_logo(logosize=lsize, position=args.logo_pos)

                # Dibujar Timestamp
                ts_text = None
                ts_pos = args.timestamp_pos

                if args.timestamp:
                    ts_text = args.timestamp
                    if ts_pos is None: ts_pos = 2
                elif ts_pos is not None:
                    # Completar metadatos faltantes desde el nombre del archivo
                    metadata.enrich_from_filename(
                        nombre_para_metadatos(args.input, input_files, base_name))
                    # En modo RGB, ignorar banda detectada y usar 'RGB' si no hay producto definido
                    if len(input_files) == 3:
                        metadata.pop('band', None)
                        if not metadata.get('product'):
                            metadata['product'] = 'RGB'
                    has_product = bool(metadata.get('product') or metadata.get('band'))
                    ts_text = metadata.format_timestamp(
                        include_satellite=True,
                        include_sensor=not has_product,
                        include_product=has_product)
                    if not ts_text:
                        from datetime import timezone
                        ts_text = datetime.now(timezone.utc).strftime("%Y/%m/%d %H:%MZ")

                if ts_text and ts_pos is not None:
                    default_fsize = max(15, int(img.width * 0.015))
                    fsize = calculate_size(args.font_size, img.width, default_fsize)
                    mapper.draw_fecha(ts_text, position=ts_pos, fontsize=fsize,
                                      color=args.font_color, bg_color=args.font_bg)

                # Dibujar Leyenda (MapDrawer)
                if args.legend_pos is not None and cpt_obj and cpt_obj.labels and palette:
                    legend_items = []
                    # Ordenar por valor para que la leyenda salga en orden
                    for val in sorted(cpt_obj.labels.keys()):
                        label = cpt_obj.labels[val]
                        idx = int(val - offset)
                        # Verificar límites de paleta
                        if 0 <= idx < 256:
                            r = palette[idx*3]
                            g = palette[idx*3+1]
                            b = palette[idx*3+2]
                            legend_items.append((label, (r, g, b)))
                    
                    if legend_items:
                        # Ajustar offset vertical si hay timestamp en la misma posición
                        v_offset = 0
                        default_fsize = max(15, int(img.width * 0.015))
                        lsize = calculate_size(args.font_size, img.width, default_fsize)
                        if args.timestamp_pos == args.legend_pos:
                             v_offset = int(lsize * 2.5)
                        mapper.draw_legend(legend_items, position=args.legend_pos, fontsize=lsize, vertical_offset=v_offset)
                
                # Recuperar la imagen del mapper por si hubo recorte
                if mapper.image:
                    img = mapper.image

                # Dibujar colorbar al final, sobre la imagen ya decorada, para no
                # interferir con la georreferencia de las capas vectoriales.
                if palette and cpt_obj:
                    barsz = img.height // 20
                    cpt_obj.draw_legend(ImageDraw.Draw(img), 0, img.height - 2*barsz, img.width, barsz,
                                    font_size=barsz//2, text_pos=args.colorbar_text_pos)

            except Exception as e:
                print(f"Error en MapDrawer: {e}", file=sys.stderr)
        else:
            print("Advertencia: MapDrawer no disponible. Se omiten decoraciones.", file=sys.stderr)

    # Si el formato de salida es JPEG, convertir a RGB (necesario si hay paleta)
    ext = os.path.splitext(output_path)[1].lower()
    if ext in ['.jpg', '.jpeg']:
        if args.alpha:
            print("Advertencia: El formato JPEG no soporta transparencia (-a). Se ignorará.", file=sys.stderr)
        img = img.convert('RGB')

    # zlib nivel 1 (el de hpsv): ~3x más rápido que el 6 por defecto de
    # Pillow, ~12 % más grande. Pillow lo ignora en JPEG.
    img.save(output_path, compress_level=1)
    print(f"Guardado en {output_path}")

    # Item de STAC (--stac). La rejilla es la del GeoTIFF salvo con --clip,
    # que es lo único aquí que la cambia; entonces la caja recortada es
    # además la huella. Falla en voz alta, como 'hpsv -j'.
    if args.stac:
        import stac_item
        stac_meta = Metadata.from_dict(metadata.to_dict())
        stac_meta.enrich_from_filename(
            nombre_para_metadatos(primary_input, input_files, base_name))
        if len(input_files) == 3:
            stac_meta.pop('band', None)
            if not stac_meta.get('product'):
                stac_meta['product'] = 'RGB'
        if args.cpt:
            stac_meta['cpt'] = os.path.basename(args.cpt)
        if cpt_obj and getattr(cpt_obj, 'units', None):
            stac_meta['units'] = cpt_obj.units
        out_crs = metadata.get('crs')
        out_grid = metadata.get('bounds')
        fp_grid = stac_input_grid
        clipped = mapper.output_grid() if (args.clip and mapper) else None
        if clipped:
            out_grid = clipped
            fp_grid = (out_crs, clipped)
        try:
            path = stac_item.emit(args.stac, output_path, out_crs,
                                  tuple(out_grid) if out_grid is not None else None,
                                  img.size, stac_meta, 'geotiff2view',
                                  footprint_grid=fp_grid)
            print(f"Item de STAC guardado en {path}")
        except Exception as e:
            print(f"Error escribiendo el Item de STAC: {e}", file=sys.stderr)
            sys.exit(1)

if __name__ == "__main__":
    main()
