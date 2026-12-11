"""
Tests para geotiff2view.py

Cubre el caso "el GeoTIFF no tiene un solo píxel válido": no se escribe imagen y
se sale con SIN_DATOS_VALIDOS (3), para que quien invoque pueda distinguirlo de
un fallo. Antes se pintaba todo del color de nodata y salía un JPG en negro que
la cadena de procesamiento contaba como producto bueno.

El caso real que lo motivó: el EVI de la pasada j01_d20260813_b45264 viene con
cero píxeles válidos desde el producto de CSPP LSR (2026-08-14).
"""

import os
import subprocess
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from geotiff2view import SIN_DATOS_VALIDOS, nombre_para_metadatos
from metadata import Metadata

rasterio = pytest.importorskip("rasterio")
from rasterio.transform import from_origin

GEOTIFF2VIEW = os.path.join(os.path.dirname(__file__), '..', 'geotiff2view.py')
CPT_DIR = os.path.join(os.path.dirname(__file__), '..', 'colortables')


# 256x256 y no menos: con imágenes muy chicas el tamaño de fuente de la barra
# de color sale 0 y PIL aborta (ImageFont: "font size must be greater than 0").
# Es un caso límite ajeno a esto, pero hunde la prueba de control si se ignora.
def _escribir_tif(ruta, datos, nodata):
    perfil = dict(driver='GTiff', height=datos.shape[0], width=datos.shape[1],
                  count=1, dtype=datos.dtype.name, crs='EPSG:4326',
                  transform=from_origin(-100, 25, 0.01, 0.01), nodata=nodata)
    with rasterio.open(ruta, 'w', **perfil) as dst:
        dst.write(datos, 1)
    return ruta


@pytest.fixture
def tif_vacio(tmp_path):
    """Float32 enteramente NaN."""
    return _escribir_tif(str(tmp_path / 'vacio.tif'),
                         np.full((256, 256), np.nan, dtype='float32'), float('nan'))


@pytest.fixture
def tif_vacio_entero(tmp_path):
    """Int16 enteramente igual a su nodata: el vacío no siempre es NaN."""
    return _escribir_tif(str(tmp_path / 'vacio_int.tif'),
                         np.full((256, 256), -999, dtype='int16'), -999)


@pytest.fixture
def tif_con_datos(tmp_path):
    datos = np.linspace(0, 1, 256 * 256).reshape(256, 256).astype('float32')
    datos[0, 0] = np.nan          # algo de nodata, pero no todo
    return _escribir_tif(str(tmp_path / 'lleno.tif'), datos, float('nan'))


def _correr(entrada, salida, *extra):
    return subprocess.run(
        [sys.executable, GEOTIFF2VIEW, entrada, '-o', salida, '-j', *extra],
        capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Sin datos válidos
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fixture_name", ['tif_vacio', 'tif_vacio_entero'])
def test_vacio_sale_con_codigo_reservado(fixture_name, tmp_path, request):
    entrada = request.getfixturevalue(fixture_name)
    salida = str(tmp_path / 'salida.jpg')

    r = _correr(entrada, salida)

    assert r.returncode == SIN_DATOS_VALIDOS
    assert not os.path.exists(salida), "no debe escribirse una imagen en negro"


def test_vacio_avisa_sin_necesidad_de_verbose(tif_vacio, tmp_path):
    """El aviso es la única señal de que el producto se quedó sin vista."""
    r = _correr(tif_vacio, str(tmp_path / 'salida.jpg'))

    assert 'Sin datos válidos' in r.stderr


def test_vacio_con_paleta(tif_vacio, tmp_path):
    """La rama con CPT es otra ruta de load_geotiff() y también debe cubrirse."""
    salida = str(tmp_path / 'salida.jpg')
    cpt = os.path.join(CPT_DIR, 'ndvi.cpt')

    r = _correr(tif_vacio, salida, '-b', '-p', cpt)

    assert r.returncode == SIN_DATOS_VALIDOS
    assert not os.path.exists(salida)


def test_vacio_no_escribe_metadatos(tif_vacio, tmp_path):
    salida = str(tmp_path / 'salida.jpg')
    meta = str(tmp_path / 'meta.json')

    r = _correr(tif_vacio, salida, '--save-metadata', meta)

    assert r.returncode == SIN_DATOS_VALIDOS
    assert not os.path.exists(meta)


# ---------------------------------------------------------------------------
# Control: con datos no cambia nada
# ---------------------------------------------------------------------------

def test_con_datos_genera_imagen(tif_con_datos, tmp_path):
    salida = str(tmp_path / 'salida.jpg')

    r = _correr(tif_con_datos, salida)

    assert r.returncode == 0
    assert os.path.exists(salida)


def test_con_datos_y_paleta_genera_imagen(tif_con_datos, tmp_path):
    salida = str(tmp_path / 'salida.jpg')
    cpt = os.path.join(CPT_DIR, 'ndvi.cpt')

    r = _correr(tif_con_datos, salida, '-b', '-p', cpt)

    assert r.returncode == 0
    assert os.path.exists(salida)


# ---------------------------------------------------------------------------
# Rótulo de un RGB de tres archivos
# ---------------------------------------------------------------------------

def test_rgb_toma_los_metadatos_del_compuesto():
    # Como lo llama run_polar2grid_avhrr.sh (tahan, 2026-11-20). Antes se leía
    # el nombre de la entrada, cuyo basename es el del tercer canal: el RGB
    # salía rotulado "Band 3A (1.6 µm)".
    canales = ['/tif/metopc_avhrr_band1_vis_20261120_152131_wgs84_geo_1000m.tif',
               '/tif/metopc_avhrr_band2_vis_20261120_152131_wgs84_geo_1000m.tif',
               '/tif/metopc_avhrr_band3a_vis_20261120_152131_wgs84_geo_1000m.tif']
    compuesto = 'rgb_metopc_avhrr_band1_2_3a_vis_20261120_152131_wgs84_geo_1000m'

    nombre = nombre_para_metadatos(','.join(canales), canales, compuesto)
    assert nombre == compuesto

    m = Metadata()
    m.enrich_from_filename(nombre)
    assert m.get('product') == 'RGB 1-2-3a'
    assert m.get('satellite') == 'Metop-C'


def test_un_archivo_conserva_la_ruta_completa():
    entrada = '/data/vistas/sounder/noaa21_atms-cris_Temperature_497mb_20260630_184728_wgs84_geo_5km.tif'
    assert nombre_para_metadatos(entrada, [entrada], 'x') == entrada


# ---------------------------------------------------------------------------
# --resample
# ---------------------------------------------------------------------------

def _png(entrada, salida, *extra):
    r = subprocess.run([sys.executable, GEOTIFF2VIEW, entrada, '-o', salida, *extra],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r


def _colores(ruta):
    """Colores de la franja superior (30 %). Solo ahí: geotiff2view dibuja la
    barra de color abajo, y con todos sus colores cualquier comparación de
    subconjuntos pasaría sin probar nada."""
    from PIL import Image
    img = Image.open(ruta).convert('RGB')
    franja = img.crop((0, 0, img.width, int(img.height * 0.3)))
    return {c for _, c in franja.getcolors(maxcolors=1 << 20)}


@pytest.fixture
def tif_rayas(tmp_path):
    """Tablero de 3 px entre dos valores lejanos de la paleta: interpolar los
    índices da colores intermedios que la imagen sin escalar no tiene. Tablero
    y no rayas: --lat-south --compress solo reduce el alto, y unas rayas
    verticales lo dejarían pasar sin mezclar nada."""
    i = np.arange(256) // 3
    datos = np.where((i[:, None] + i[None, :]) % 2 == 0, 0.1, 0.9).astype('float32')
    return _escribir_tif(str(tmp_path / 'rayas.tif'), datos, float('nan'))


@pytest.mark.parametrize('extra', [['--scale', '0.37'],
                                   ['--lat-south', '22', '--compress']])
def test_cpt_auto_es_nearest(tif_rayas, tmp_path, extra):
    """Con CPT, 'auto' no mezcla índices: ni al escalar ni al comprimir para
    la barra (esto último usaba LANCZOS sobre los índices hasta 2026-12)."""
    cpt = os.path.join(CPT_DIR, 'ndvi.cpt')
    base = str(tmp_path / 'base.png')
    _png(tif_rayas, base, '-p', cpt)
    out = str(tmp_path / 'out.png')
    _png(tif_rayas, out, '-p', cpt, *extra)
    assert _colores(out) <= _colores(base)


def test_cpt_con_interpolacion_avisa(tif_rayas, tmp_path):
    cpt = os.path.join(CPT_DIR, 'ndvi.cpt')
    r = _png(tif_rayas, str(tmp_path / 'out.png'), '-p', cpt,
             '--scale', '0.37', '--resample', 'lanczos')
    assert '--resample lanczos con --cpt' in r.stderr


def test_sin_cpt_nearest_no_interpola(tif_rayas, tmp_path):
    base = str(tmp_path / 'base.png')
    _png(tif_rayas, base)
    near = str(tmp_path / 'near.png')
    _png(tif_rayas, near, '--scale', '0.37', '--resample', 'nearest')
    lanc = str(tmp_path / 'lanc.png')
    _png(tif_rayas, lanc, '--scale', '0.37')
    assert _colores(near) <= _colores(base)
    assert not _colores(lanc) <= _colores(base)
