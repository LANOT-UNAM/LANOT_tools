"""
Tests para mapdrawer.py

Cubre:
- MapDrawer.set_image() / set_bounds() sin proyección
- draw_fecha() modifica la imagen (no lanza excepción, imagen no toda negra)
- draw_logo() sin logo en disco no lanza excepción
- overlay_glm() delega en render_glm_layer() con los parámetros correctos
  y compone la capa sobre self.image
- CLI --metadata: sólo acepta el Item de STAC de hpsv y falla en voz alta
- calculate_size / layer_width: < 1 es fracción del ancho, >= 1 píxeles
- LazyGeoTIFF: --clip lee solo la ventana y da los mismos píxeles que PIL
"""

import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch
import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from mapdrawer import (MapDrawer, LazyGeoTIFF, make_south_room, calculate_size,
                       layer_width)
from metadata import Metadata


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _solid_image(w=200, h=100, color=(50, 50, 50)):
    """Imagen PIL RGB rellena de un color sólido."""
    return Image.new('RGB', (w, h), color)


def _rgba_layer(w=200, h=100, color=(255, 255, 0, 128)):
    """Imagen RGBA con color sólido semitransparente."""
    return Image.new('RGBA', (w, h), color)


# Rejilla fija de GOES-18. Literal: la tabla de alias GOES_PROJECTIONS se borró
# en la fase 4 de STAC y el CRS ya sólo llega de los datos.
GOES18_PROJ = ('+proj=geos +h=35786023.0 +lon_0=-137.0 +sweep=x '
               '+a=6378137.0 +b=6356752.31414 +units=m +no_defs')


def _meta_with_bounds():
    return Metadata(
        crs=GOES18_PROJ,
        bounds=(-3627271.29, 1583174.66, 1382771.93, 4589200.59),
        satellite='GOES-18',
        timestamp='2026:04:28 19:15:00',
        image_size=(200, 100),
    )


# ---------------------------------------------------------------------------
# set_image / set_bounds
# ---------------------------------------------------------------------------

class TestSetters:
    def test_set_image(self):
        mapper = MapDrawer()
        img = _solid_image()
        mapper.set_image(img)
        assert mapper.image is img

    def test_set_bounds_updates_bounds_dict(self):
        mapper = MapDrawer()
        mapper.set_bounds(-130.0, 50.0, -60.0, 20.0)
        assert mapper.bounds['ulx'] == pytest.approx(-130.0)
        assert mapper.bounds['uly'] == pytest.approx(50.0)
        assert mapper.bounds['lrx'] == pytest.approx(-60.0)
        assert mapper.bounds['lry'] == pytest.approx(20.0)

    def test_image_none_by_default(self):
        mapper = MapDrawer()
        assert mapper.image is None


# ---------------------------------------------------------------------------
# crop
# ---------------------------------------------------------------------------

class TestCrop:
    """Los bounds tras un recorte deben describir los píxeles que quedaron.

    Si no, todo lo que se dibuje después (costas, estados, grilla) se convierte
    de lon/lat a píxel con una escala equivocada y sale desplazado.
    """

    def _mapper(self):
        # 200x100 px sobre 100°x50°: 2 px por grado en ambos ejes.
        mapper = MapDrawer()
        mapper.set_image(_solid_image(w=200, h=100))
        mapper.set_bounds(-130.0, 50.0, -30.0, 0.0)
        return mapper

    def test_crop_inside_data_keeps_requested_bounds(self):
        mapper = self._mapper()
        mapper.crop(-120.0, 40.0, -50.0, 10.0)

        assert mapper.image.size == (140, 60)
        assert mapper.bounds['ulx'] == pytest.approx(-120.0)
        assert mapper.bounds['uly'] == pytest.approx(40.0)
        assert mapper.bounds['lrx'] == pytest.approx(-50.0)
        assert mapper.bounds['lry'] == pytest.approx(10.0)

    def test_crop_past_east_edge_clamps_bounds_to_data(self):
        # El caso real: recortes definidos para GOES-19 (a1, atlantic) pedidos
        # sobre una imagen de GOES-18, que no llega tan al este.
        mapper = self._mapper()
        mapper.crop(-120.0, 40.0, -10.0, 10.0)

        # La imagen se topa con el borde este, y los bounds deben decirlo.
        assert mapper.image.size == (180, 60)
        assert mapper.bounds['lrx'] == pytest.approx(-30.0)
        assert mapper.bounds['ulx'] == pytest.approx(-120.0)

    def test_crop_past_every_edge_clamps_to_full_extent(self):
        mapper = self._mapper()
        mapper.crop(-200.0, 80.0, 20.0, -40.0)

        assert mapper.image.size == (200, 100)
        assert mapper.bounds['ulx'] == pytest.approx(-130.0)
        assert mapper.bounds['uly'] == pytest.approx(50.0)
        assert mapper.bounds['lrx'] == pytest.approx(-30.0)
        assert mapper.bounds['lry'] == pytest.approx(0.0)

    def test_clamped_crop_does_not_move_geography(self):
        # La invariante que fallaba: un punto conocido debe caer en el mismo
        # píxel de la imagen antes y después del recorte, salvo el desplazamiento
        # del borde izquierdo. Es lo que hace que las costas calcen con la imagen.
        mapper = self._mapper()
        u_full, v_full = mapper._geo2pixel(-60.0, 20.0)

        # El recorte empieza en -120°, o sea 10° (20 px) a la derecha de -130°.
        mapper.crop(-120.0, 40.0, -10.0, 10.0)
        u_crop, v_crop = mapper._geo2pixel(-60.0, 20.0)

        assert (u_crop, v_crop) == (u_full - 20, v_full - 20)


# ---------------------------------------------------------------------------
# draw_fecha
# ---------------------------------------------------------------------------

class TestDrawFecha:
    def test_no_exception_with_string(self):
        mapper = MapDrawer()
        mapper.set_image(_solid_image())
        # No debe lanzar excepción
        mapper.draw_fecha("2026/04/28 19:27Z", position=2, fontsize=15)

    def test_no_exception_with_datetime(self):
        from datetime import datetime
        mapper = MapDrawer()
        mapper.set_image(_solid_image())
        dt = datetime(2026, 4, 28, 19, 27)
        mapper.draw_fecha(dt, position=0, fontsize=15)

    def test_image_modified(self):
        """La imagen no debe ser idéntica tras draw_fecha (se escribió texto)."""
        mapper = MapDrawer()
        img = _solid_image(color=(50, 50, 50))
        mapper.set_image(img)
        original = np.array(img.copy())
        mapper.draw_fecha("2026/04/28 19:27Z", position=2, fontsize=20, color='white')
        after = np.array(mapper.image)
        assert not np.array_equal(original, after), \
            "La imagen no cambió tras draw_fecha"

    def test_no_exception_without_image(self):
        """Llamar draw_fecha sin imagen no debe lanzar excepción."""
        mapper = MapDrawer()
        mapper.draw_fecha("2026/04/28 19:27Z")

    @pytest.mark.parametrize("position", [0, 1, 2, 3])
    def test_all_positions(self, position):
        mapper = MapDrawer()
        mapper.set_image(_solid_image(w=400, h=200))
        mapper.draw_fecha("2026/04/28 19:27Z", position=position, fontsize=15)


# ---------------------------------------------------------------------------
# draw_logo
# ---------------------------------------------------------------------------

class TestDrawLogo:
    def test_no_exception_when_logo_missing(self):
        """Si el logo no existe en el path, no debe lanzar excepción."""
        mapper = MapDrawer(lanot_dir='/no/existe')
        mapper.set_image(_solid_image())
        # Sólo imprime advertencia; no debe lanzar
        mapper.draw_logo(position=3)

    def test_no_exception_without_image(self):
        mapper = MapDrawer(lanot_dir='/no/existe')
        mapper.draw_logo(position=0)


# ---------------------------------------------------------------------------
# overlay_glm
# ---------------------------------------------------------------------------

class TestOverlayGlm:
    def test_calls_render_glm_layer_with_correct_args(self):
        """overlay_glm debe llamar a render_glm_layer con los archivos y metadata."""
        mapper = MapDrawer()
        img = _solid_image()
        mapper.set_image(img)
        meta = _meta_with_bounds()

        glm_files = ['a.nc', 'b.nc']
        fake_layer = _rgba_layer(w=200, h=100, color=(255, 255, 0, 100))

        # render_glm_layer se importa localmente en overlay_glm, hay que parchear
        # el módulo glm_renderer directamente, no mapdrawer
        with patch('glm_renderer.render_glm_layer', return_value=fake_layer) as mock_render:
            mapper.overlay_glm(glm_files, meta, color=(255, 255, 0))

        mock_render.assert_called_once()
        call_args = mock_render.call_args
        assert call_args[0][0] == glm_files
        assert call_args[0][1] is meta
        assert call_args[1]['base_color'] == (255, 255, 0)

    def test_image_size_injected_into_metadata(self):
        """overlay_glm debe inyectar image_size en metadata antes de llamar al renderer."""
        mapper = MapDrawer()
        img = _solid_image(w=300, h=150)
        mapper.set_image(img)
        meta = _meta_with_bounds()
        meta.pop('image_size', None)  # eliminar si existía

        with patch('glm_renderer.render_glm_layer', return_value=None):
            mapper.overlay_glm(['fake.nc'], meta)

        assert meta.get('image_size') == (300, 150)

    def test_image_composited_when_layer_returned(self):
        """Si render_glm_layer devuelve una capa, la imagen debe cambiar."""
        mapper = MapDrawer()
        base_color = (50, 50, 50)
        img = _solid_image(w=200, h=100, color=base_color)
        mapper.set_image(img)
        meta = _meta_with_bounds()

        # Capa completamente amarilla y semitransparente
        fake_layer = _rgba_layer(w=200, h=100, color=(255, 255, 0, 200))

        with patch('glm_renderer.render_glm_layer', return_value=fake_layer):
            mapper.overlay_glm(['fake.nc'], meta)

        result_arr = np.array(mapper.image.convert('RGB'))
        # La imagen resultante debe diferir del fondo gris oscuro
        assert result_arr.mean() > np.array(img.convert('RGB')).mean()

    def test_image_unchanged_when_layer_is_none(self):
        """Si render_glm_layer devuelve None, la imagen no debe cambiar."""
        mapper = MapDrawer()
        img = _solid_image()
        mapper.set_image(img)
        original_arr = np.array(img.copy())
        meta = _meta_with_bounds()

        with patch('glm_renderer.render_glm_layer', return_value=None):
            mapper.overlay_glm(['fake.nc'], meta)

        after_arr = np.array(mapper.image.convert('RGB'))
        assert np.array_equal(original_arr, after_arr)

    def test_no_exception_without_image(self):
        """overlay_glm sin imagen establecida no debe lanzar excepción."""
        mapper = MapDrawer()
        meta = _meta_with_bounds()
        # No se llega a importar render_glm_layer porque la guardia de imagen sale antes
        mapper.overlay_glm(['fake.nc'], meta)

    def test_glm_renderer_import_error_handled(self):
        """Si glm_renderer no se puede importar, no debe lanzar excepción."""
        mapper = MapDrawer()
        mapper.set_image(_solid_image())
        meta = _meta_with_bounds()

        with patch.dict('sys.modules', {'glm_renderer': None}):
            # ImportError al intentar from glm_renderer import render_glm_layer
            # El método debe capturarlo gracefully
            try:
                mapper.overlay_glm(['fake.nc'], meta)
            except ImportError:
                pytest.fail("overlay_glm lanzó ImportError en lugar de manejarlo")


# ---------------------------------------------------------------------------
# make_south_room
# ---------------------------------------------------------------------------

def _meta_geo(bottom=20.0, top=40.0):
    """Metadata con bounds geográficos (left, bottom, right, top)."""
    return Metadata(crs='EPSG:4326', bounds=(-120.0, bottom, -100.0, top))


class TestMakeSouthRoom:
    def test_noop_si_el_sur_ya_alcanza_la_latitud(self):
        """Si el borde sur ya está al sur de lat_south no se toca nada."""
        img = _solid_image(w=100, h=200)
        meta = _meta_geo(bottom=5.0)
        out, out_meta = make_south_room(img, meta, lat_south=11.0)
        assert out is img
        assert tuple(out_meta['bounds']) == (-120.0, 5.0, -100.0, 40.0)

    def test_noop_sin_bounds(self):
        img = _solid_image(w=100, h=200)
        out, out_meta = make_south_room(img, Metadata(crs='EPSG:4326'), lat_south=11.0)
        assert out is img

    def test_desplaza_conserva_tamano_y_escala(self):
        """Con el norte vacío: mismo tamaño y los mismos grados por píxel."""
        img = _solid_image(w=100, h=200)
        img.paste((0, 0, 0), (0, 0, 100, 100))  # 100 filas vacías arriba; pad = 90
        meta = _meta_geo(bottom=20.0, top=40.0)  # 0.1 grados/píxel
        out, out_meta = make_south_room(img, meta, lat_south=11.0)

        assert out.size == img.size
        left, bottom, right, top = out_meta['bounds']
        assert (left, right) == (-120.0, -100.0)
        assert bottom == pytest.approx(11.0, abs=0.1)
        assert (top - bottom) / out.height == pytest.approx(0.1, rel=1e-6)

    def test_desplaza_deja_vacio_el_sur(self):
        """Las filas liberadas abajo quedan en el color de relleno."""
        img = _solid_image(w=100, h=200, color=(50, 50, 50))
        out, _ = make_south_room(img, _meta_geo(), lat_south=11.0)
        arr = np.array(out)
        assert (arr[-1] == 0).all()
        assert (arr[0] == 50).all()

    def test_no_recorta_filas_con_dato(self):
        """Pasada corta con dato hasta arriba: el norte no se pierde y el lienzo
        crece solo lo que ocupa la barra, no hasta lat_south."""
        img = _solid_image(w=100, h=200, color=(50, 50, 50))
        meta = _meta_geo(bottom=20.0, top=40.0)  # pad = 90 filas, ninguna vacía
        out, out_meta = make_south_room(img, meta, lat_south=11.0)

        assert out.size == (100, 223)           # ceil(200 / 9) = 23 filas más
        arr = np.array(out)
        assert (arr[:200] == 50).all()          # todo el dato, intacto
        assert (arr[200:] == 0).all()           # el espacio nuevo, vacío
        left, bottom, right, top = out_meta['bounds']
        assert top == 40.0
        assert bottom == pytest.approx(17.7)    # no llega a 11: no hace falta
        assert (top - bottom) / out.height == pytest.approx(0.1, rel=1e-6)

    def test_franja_libre_alcanza_para_la_barra(self):
        """Las filas vacías de abajo cubren las 2*(alto//20) donde va la barra."""
        for h in (57, 200, 410, 1369, 2738):
            img = _solid_image(w=50, h=h, color=(50, 50, 50))
            out, _ = make_south_room(img, _meta_geo(bottom=28.0, top=40.0), lat_south=11.0)
            libres = out.height - h
            assert libres >= 2 * (out.height // 20), h
            assert libres <= h // 9 + 2, h        # y no mucho más

    def test_recorta_solo_lo_vacio(self):
        """Norte con filas vacías que bastan para la barra: se usan y no se crece."""
        img = _solid_image(w=100, h=200, color=(50, 50, 50))
        img.paste((0, 0, 0), (0, 0, 100, 30))   # 30 filas vacías arriba; pad = 90
        out, out_meta = make_south_room(img, _meta_geo(), lat_south=11.0)

        assert out.size == (100, 200)
        arr = np.array(out)
        assert (arr[:170] == 50).all()
        assert (arr[170:] == 0).all()
        assert out_meta['bounds'][3] == pytest.approx(37.0)
        assert out_meta['bounds'][1] == pytest.approx(17.0)

    def test_recorta_lo_vacio_y_crece_lo_que_falta(self):
        """Pocas filas vacías arriba: se usan y se crece hasta cubrir la barra."""
        img = _solid_image(w=100, h=200, color=(50, 50, 50))
        img.paste((0, 0, 0), (0, 0, 100, 5))    # 5 vacías; la barra pide ~20
        out, _ = make_south_room(img, _meta_geo(), lat_south=11.0)
        libres = out.height - 195
        assert out.height > 200
        assert libres >= 2 * (out.height // 20)

    def test_paleta_usa_el_indice_de_nodata(self):
        """En modo P, 'vacío' es el índice de nodata, no el 0."""
        img = Image.new('P', (100, 200), 5)
        img.paste(255, (0, 0, 100, 100))         # 100 filas de nodata arriba
        out, _ = make_south_room(img, _meta_geo(), lat_south=11.0, n_idx=255)
        assert out.size == img.size
        assert (np.array(out)[-90:] == 255).all()

    def test_mascara_sigue_a_los_pixeles_al_crecer(self):
        img = _solid_image(w=100, h=200)
        meta = _meta_geo()
        meta['nodata_mask'] = np.zeros((200, 100), dtype=bool)
        out, out_meta = make_south_room(img, meta, lat_south=11.0)
        mask = out_meta['nodata_mask']
        assert mask.shape == (out.height, out.width)
        assert not mask[:200].any() and mask[200:].all()

    def test_comprime_preserva_el_norte(self):
        """Con compress=True el borde norte no se mueve y el sur baja a lat_south."""
        img = _solid_image(w=100, h=200)
        out, out_meta = make_south_room(img, _meta_geo(), lat_south=11.0, compress=True)

        assert out.size == img.size
        left, bottom, right, top = out_meta['bounds']
        assert top == 40.0
        assert bottom == 11.0

    def test_comprimir_noop_si_el_relleno_no_cabe(self):
        """Comprimiendo, si el espacio pedido excede la imagen se devuelve sin cambios."""
        img = _solid_image(w=100, h=200)
        meta = _meta_geo(bottom=20.0, top=40.0)
        out, out_meta = make_south_room(img, meta, lat_south=-100.0, compress=True)
        assert out is img
        assert tuple(out_meta['bounds']) == (-120.0, 20.0, -100.0, 40.0)

    def test_desplazar_con_relleno_mayor_que_la_imagen(self):
        """Pasada de muy pocos gránulos: la barra igual cabe, creciendo lo suyo."""
        img = _solid_image(w=100, h=200)
        out, _ = make_south_room(img, _meta_geo(), lat_south=-100.0)
        assert out.size == (100, 223)


# ---------------------------------------------------------------------------
# CLI --metadata
# ---------------------------------------------------------------------------

MAPDRAWER = os.path.join(os.path.dirname(__file__), '..', 'mapdrawer.py')


class TestMetadataCli:
    """Un --metadata ilegible no puede degradar a una imagen sin georreferencia:
    antes se ignoraba en silencio y el error sólo se veía en lo publicado."""

    def _run(self, tmp_path, meta_path):
        img = tmp_path / 'img.png'
        _solid_image().save(img)
        return subprocess.run(
            [sys.executable, MAPDRAWER, str(img), '-m', str(meta_path),
             '-o', str(tmp_path / 'out.png')],
            capture_output=True, text=True, timeout=120)

    def test_flat_sidecar_exits_1(self, tmp_path):
        flat = tmp_path / 'flat.json'
        flat.write_text(json.dumps({'crs': 'goes18', 'bounds': [0, 0, 1, 1]}))
        r = self._run(tmp_path, flat)
        assert r.returncode == 1
        assert 'no es un Item de STAC' in r.stderr
        assert not (tmp_path / 'out.png').exists()

    def test_missing_metadata_file_exits_1(self, tmp_path):
        r = self._run(tmp_path, tmp_path / 'no_existe.json')
        assert r.returncode == 1
        assert 'no existe' in r.stderr
        assert not (tmp_path / 'out.png').exists()


# ---------------------------------------------------------------------------
# Tamaños: < 1 es fracción del ancho, >= 1 píxeles
# ---------------------------------------------------------------------------

class TestCalculateSize:
    @pytest.mark.parametrize('value, expected', [
        ('0.0005', 5), ('0.5', 5000), ('1', 1), ('1.0', 1), ('2', 2),
        ('0.05%', 5), (None, 7), ('abc', 7), ('abc%', 7),
    ])
    def test_rule(self, value, expected):
        assert calculate_size(value, 10000, default=7) == expected


class TestLayerWidth:
    def test_default_is_one_pixel(self, capsys):
        assert layer_width(None, 1276) == 1
        assert layer_width('', 1276) == 1
        assert capsys.readouterr().err == ''

    def test_relative_never_below_one_pixel(self):
        assert layer_width('0.0005', 500) == 1  # int(0.25) = 0

    def test_relative_scales_with_width(self, capsys):
        assert layer_width('0.0005', 10000) == 5
        assert capsys.readouterr().err == ''

    def test_one_is_a_pixel_not_the_whole_image(self, capsys):
        assert layer_width('1', 1276) == 1
        assert layer_width('1.0', 1276) == 1
        assert layer_width('2', 1276) == 2
        assert capsys.readouterr().err == ''

    @pytest.mark.parametrize('value', ['0.5', '5%'])
    def test_warns_on_huge_relative_width(self, value, capsys):
        """El caso de mesoescala: 0.5 pensado como «línea fina» es media imagen."""
        width = layer_width(value, 1276, name=f'--layer COASTLINE:white:{value}')
        assert width > 12
        err = capsys.readouterr().err
        assert 'Advertencia' in err and 'COASTLINE:white' in err

    def test_same_rule_in_all_tools(self):
        """geotiff2view y ash_view_generator no pueden volver a leer píxeles
        por su cuenta: usan las funciones de mapdrawer."""
        import geotiff2view
        assert geotiff2view.calculate_size is calculate_size
        assert geotiff2view.layer_width is layer_width
        root = os.path.join(os.path.dirname(__file__), '..')
        # mapdrawer.py sí tiene float(parts[2]), pero es la latitud de --shape;
        # su grosor de capa lo cubre test_cli_warns_on_half_image_width.
        for name in ('geotiff2view.py', 'ash_view_generator.py'):
            with open(os.path.join(root, name)) as f:
                assert 'float(parts[2])' not in f.read(), name

    def test_cli_warns_on_half_image_width(self, tmp_path):
        img = tmp_path / 'img.png'
        _solid_image().save(img)
        r = subprocess.run(
            [sys.executable, MAPDRAWER, str(img), '--bounds=-120,40,-80,10',
             '--layer', 'COASTLINE:white:0.5', '-o', str(tmp_path / 'out.png')],
            capture_output=True, text=True, timeout=120)
        assert 'Advertencia' in r.stderr and '0.5' in r.stderr


# ---------------------------------------------------------------------------
# LazyGeoTIFF: --clip lee solo la ventana
# ---------------------------------------------------------------------------

def _write_geotiff(path, arr, **profile):
    """GeoTIFF en 4326 sobre (-120, 10, -80, 40), en tiles de 16 como los de
    hpsv (512) para que la lectura por ventana cruce bordes de tile."""
    import rasterio
    from rasterio.transform import from_bounds
    count, h, w = arr.shape
    opts = dict(driver='GTiff', width=w, height=h, count=count, dtype='uint8',
                crs='EPSG:4326', transform=from_bounds(-120, 10, -80, 40, w, h),
                tiled=True, blockxsize=16, blockysize=16, compress='deflate')
    opts.update(profile)
    colormap = opts.pop('colormap', None)
    with rasterio.open(path, 'w', **opts) as dst:
        dst.write(arr)
        if colormap:
            dst.write_colormap(1, colormap)


class TestLazyGeoTIFF:
    BOX = (13, 7, 61, 45)  # no alineada a los tiles de 16

    @pytest.fixture
    def rng(self):
        return np.random.default_rng(0)

    def test_rgb_window_matches_pil(self, tmp_path, rng):
        path = tmp_path / 'rgb.tif'
        _write_geotiff(path, rng.integers(0, 256, (3, 60, 80), dtype=np.uint8),
                       photometric='RGB')
        lazy = LazyGeoTIFF.open(str(path))
        assert lazy is not None and lazy.size == (80, 60)
        expected = Image.open(path).convert('RGB').crop(self.BOX)
        got = lazy.crop(self.BOX)
        assert got.mode == 'RGB'
        assert np.array_equal(np.array(got), np.array(expected))

    def test_gray_window_matches_pil(self, tmp_path, rng):
        path = tmp_path / 'gray.tif'
        _write_geotiff(path, rng.integers(0, 256, (1, 60, 80), dtype=np.uint8))
        lazy = LazyGeoTIFF.open(str(path))
        assert lazy is not None
        expected = Image.open(path).convert('RGB').crop(self.BOX)
        assert np.array_equal(np.array(lazy.crop(self.BOX)), np.array(expected))

    def test_palette_falls_back_to_pil(self, tmp_path, rng):
        """Con paleta (PIL modo P) convert('RGB') aplica colores que la
        ventana cruda no tiene: se lee completo con PIL."""
        path = tmp_path / 'pal.tif'
        _write_geotiff(path, rng.integers(0, 4, (1, 60, 80), dtype=np.uint8),
                       photometric='PALETTE',
                       colormap={i: (60 * i, 0, 0, 255) for i in range(4)})
        assert Image.open(path).mode == 'P'
        assert LazyGeoTIFF.open(str(path)) is None

    def test_colormap_on_gray_matches_pil(self, tmp_path, rng):
        """GDAL por omisión guarda la tabla con Photometric=MinIsBlack: PIL la
        ignora y lee gris, y la ventana tiene que dar lo mismo."""
        path = tmp_path / 'cmap.tif'
        _write_geotiff(path, rng.integers(0, 4, (1, 60, 80), dtype=np.uint8),
                       colormap={i: (60 * i, 0, 0, 255) for i in range(4)})
        lazy = LazyGeoTIFF.open(str(path))
        assert lazy is not None
        expected = Image.open(path).convert('RGB').crop(self.BOX)
        assert np.array_equal(np.array(lazy.crop(self.BOX)), np.array(expected))

    def test_cli_clip_same_pixels_as_png(self, tmp_path, rng):
        """El mismo --clip sobre el GeoTIFF (ventana) y sobre un PNG con
        --bounds (lectura completa) da la misma imagen."""
        arr = rng.integers(0, 256, (3, 60, 80), dtype=np.uint8)
        tif = tmp_path / 'img.tif'
        _write_geotiff(tif, arr, photometric='RGB')
        png = tmp_path / 'img.png'
        Image.fromarray(np.moveaxis(arr, 0, -1), 'RGB').save(png)
        clip = '--clip=-110,35,-90,20'
        for src, extra in ((tif, []), (png, ['--bounds=-120,40,-80,10'])):
            r = subprocess.run(
                [sys.executable, MAPDRAWER, str(src), clip, *extra,
                 '-o', str(tmp_path / (src.stem + src.suffix[1:] + '.png'))],
                capture_output=True, text=True, timeout=120)
            assert r.returncode == 0, r.stderr
        a = np.array(Image.open(tmp_path / 'imgtif.png'))
        b = np.array(Image.open(tmp_path / 'imgpng.png'))
        assert a.shape == (30, 40, 3)
        assert np.array_equal(a, b)


# ---------------------------------------------------------------------------
# LANOT_DIR sustituye a /usr/local/share/lanot
# ---------------------------------------------------------------------------

REPO = os.path.join(os.path.dirname(__file__), '..')


def _resource_dir(module, attr, lanot_dir):
    """Valor de module.attr importado con LANOT_DIR=lanot_dir (None: sin ella)."""
    env = {k: v for k, v in os.environ.items() if k != 'LANOT_DIR'}
    if lanot_dir is not None:
        env['LANOT_DIR'] = lanot_dir
    r = subprocess.run(
        [sys.executable, '-c', f'import {module}; print({module}.{attr})'],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class TestLanotDir:
    @pytest.mark.parametrize('module, attr, suffix', [
        ('mapdrawer', 'GLOBAL_LANOT_DIR', ''),
        ('geotiff2view', 'GLOBAL_CPT_DIR', '/colortables'),
    ])
    def test_env_and_default(self, tmp_path, module, attr, suffix):
        assert _resource_dir(module, attr, str(tmp_path)) == str(tmp_path) + suffix
        default = '/usr/local/share/lanot' + suffix
        assert _resource_dir(module, attr, None) == default
        # Vacía cuenta como no definida: no buscar recursos en el cwd
        assert _resource_dir(module, attr, '') == default

    def test_layers_read_from_lanot_dir(self, tmp_path):
        img = tmp_path / 'img.png'
        _solid_image().save(img)
        env = dict(os.environ, LANOT_DIR=str(tmp_path / 'recursos'))
        r = subprocess.run(
            [sys.executable, MAPDRAWER, str(img), '--bounds=-120,40,-80,10',
             '--layer', 'MEXSTATES:white:1', '-o', str(tmp_path / 'out.png')],
            env=env, capture_output=True, text=True, timeout=120)
        expected = os.path.join(str(tmp_path / 'recursos'), 'gpkg', 'mexico_estados.gpkg')
        assert expected in r.stdout + r.stderr


# ---------------------------------------------------------------------------
# --resample
# ---------------------------------------------------------------------------

def _two_colors(w=200, h=100):
    """Rayas verticales rojo/azul de 3 px: cualquier interpolación las mezcla."""
    a = np.zeros((h, w, 3), np.uint8)
    a[:, :] = (200, 0, 0)
    a[:, (np.arange(w) // 3) % 2 == 1] = (0, 0, 200)
    return Image.fromarray(a, 'RGB')


def _colors(img):
    return {c for _, c in img.convert('RGB').getcolors(maxcolors=1 << 20)}


class TestResampleHelpers:
    def test_auto_keeps_old_filters(self):
        from mapdrawer import pil_resample, warp_resampling
        from rasterio.warp import Resampling
        assert pil_resample('auto') == Image.Resampling.LANCZOS
        assert warp_resampling('auto') == Resampling.bilinear

    @pytest.mark.parametrize('name, pil, rio', [
        ('nearest', 'NEAREST', 'nearest'),
        ('bilinear', 'BILINEAR', 'bilinear'),
        ('cubic', 'BICUBIC', 'cubic'),
        ('lanczos', 'LANCZOS', 'lanczos'),
        ('average', 'BOX', 'average'),
    ])
    def test_same_name_both_libraries(self, name, pil, rio):
        from mapdrawer import pil_resample, warp_resampling, RESAMPLE_CHOICES
        from rasterio.warp import Resampling
        assert name in RESAMPLE_CHOICES
        assert pil_resample(name) == getattr(Image.Resampling, pil)
        assert warp_resampling(name) == getattr(Resampling, rio)

    @pytest.mark.parametrize('name', ['auto', 'lanczos', 'cubic', 'average'])
    def test_palette_mode_always_nearest(self, name):
        from mapdrawer import pil_resample
        assert pil_resample(name, 'P') == Image.Resampling.NEAREST


class TestWarpResample:
    def _warp(self, img, resample):
        from mapdrawer import warp_pil_image
        out, *_ = warp_pil_image(img, 'EPSG:4326', (-110, 10, -90, 30),
                                 'EPSG:3857', resample=resample)
        return out

    def test_nearest_does_not_invent_colors(self):
        pytest.importorskip('rasterio')
        img = _two_colors()
        out = np.array(self._warp(img, 'nearest'))
        valid = out[..., 3] == 255
        got = {tuple(p) for p in out[valid][:, :3]}
        assert got <= _colors(img)

    def test_bilinear_mixes_colors(self):
        """Control: sin él, el test de nearest pasaría también con bilinear."""
        pytest.importorskip('rasterio')
        img = _two_colors()
        out = np.array(self._warp(img, 'bilinear'))
        got = {tuple(p) for p in out[out[..., 3] == 255][:, :3]}
        assert not got <= _colors(img)

    @pytest.mark.parametrize('resample', ['cubic', 'lanczos'])
    def test_overshoot_is_clipped_not_wrapped(self, resample):
        """cubic y lanczos dan > 255 junto a un borde; sin clip, astype(uint8)
        lo vuelve casi negro (269 -> 13)."""
        pytest.importorskip('rasterio')
        a = np.full((100, 200, 3), 255, np.uint8)
        a[:, ::8] = 0
        a[:, 1::8] = 0
        img = Image.fromarray(a, 'RGB')
        near = np.array(self._warp(img, 'nearest'))[..., 0]
        out = np.array(self._warp(img, resample))
        r, alpha = out[..., 0], out[..., 3]
        wrapped = (near == 255) & (r < 30) & (alpha == 255)
        assert wrapped.sum() == 0


class TestResampleCli:
    def _run(self, tmp_path, *extra):
        src = tmp_path / 'in.png'
        _two_colors().save(src)
        out = tmp_path / 'out.png'
        r = subprocess.run([sys.executable, MAPDRAWER, str(src), '-o', str(out), *extra],
                           capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        return Image.open(out)

    @pytest.mark.parametrize('size', [['--scale', '0.37'], ['--outsize', '77x41']])
    def test_nearest_keeps_colors(self, tmp_path, size):
        out = self._run(tmp_path, *size, '--resample', 'nearest')
        assert _colors(out) <= _colors(_two_colors())

    @pytest.mark.parametrize('size', [['--scale', '0.37'], ['--outsize', '77x41']])
    def test_default_still_interpolates(self, tmp_path, size):
        out = self._run(tmp_path, *size)
        assert not _colors(out) <= _colors(_two_colors())

    def test_outsize_size_unchanged_by_resample(self, tmp_path):
        out = self._run(tmp_path, '--outsize', '77x41', '--resample', 'average')
        assert out.size == (77, 41)

    def test_invalid_name_rejected(self, tmp_path):
        src = tmp_path / 'in.png'
        _two_colors().save(src)
        r = subprocess.run([sys.executable, MAPDRAWER, str(src), '-o', str(tmp_path / 'o.png'),
                            '--resample', 'gauss'], capture_output=True, text=True, timeout=120)
        assert r.returncode == 2
        assert 'invalid choice' in r.stderr or 'opción inválida' in r.stderr
