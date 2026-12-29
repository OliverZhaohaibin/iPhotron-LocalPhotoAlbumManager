"""Tests for the QRhi-backed image renderer helpers."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6", reason="PySide6 is required for QRhi renderer tests")

from PySide6.QtCore import QByteArray, QPointF, QSize
from PySide6.QtGui import QColor, QImage, QRhiTexture
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

from iPhoto.gui.ui.widgets import rhi_image_renderer
from iPhoto.gui.ui.widgets.rhi_image_renderer import RhiImageRenderer


def _image(width: int = 8, height: int = 8) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    image.fill(0xFF123456)
    return image


class _FakeBuffer:
    def __init__(self, create_result: bool | None = True) -> None:
        self.create_result = create_result
        self.create_calls = 0
        self.destroyed = False

    def create(self) -> bool | None:
        self.create_calls += 1
        return self.create_result

    def destroy(self) -> None:
        self.destroyed = True


class _FakeTexture:
    def __init__(
        self,
        size: QSize | None = None,
        *,
        create_result: bool | None = True,
    ) -> None:
        self.destroyed = False
        self._size = size or QSize(8, 8)
        self.create_result = create_result

    def create(self) -> bool | None:
        return self.create_result

    def pixelSize(self):  # noqa: N802 - mirrors QRhi API
        return self._size

    def destroy(self) -> None:
        self.destroyed = True


class _FakeRhi:
    def __init__(self, buffer: _FakeBuffer | None) -> None:
        self.buffer = buffer
        self.new_buffer_calls = 0

    def newBuffer(self, *args):  # noqa: N802 - mirrors QRhi API
        self.new_buffer_calls += 1
        return self.buffer


class _FakeResourceUpdateBatch:
    def __init__(self) -> None:
        self.dynamic_updates: list[tuple[object, int, int, bytes]] = []
        self.texture_uploads: list[tuple[object, object]] = []

    def updateDynamicBuffer(self, buffer, offset, size, data):  # noqa: N802
        self.dynamic_updates.append((buffer, offset, size, data))

    def uploadTexture(self, texture, description):  # noqa: N802
        self.texture_uploads.append((texture, description))


class _FailingResourceUpdateBatch(_FakeResourceUpdateBatch):
    def uploadTexture(self, texture, description):  # noqa: N802
        raise RuntimeError("simulated upload failure")


class _FakeTextureRhi:
    def __init__(self, *, create_result: bool | None = True) -> None:
        self.create_result = create_result
        self.new_texture_calls = 0

    def newTexture(self, _fmt, size, *_args):  # noqa: N802 - mirrors QRhi API
        self.new_texture_calls += 1
        return _FakeTexture(QSize(size), create_result=self.create_result)


class _FakeRenderRhi:
    def __init__(self) -> None:
        self.batch = _FakeResourceUpdateBatch()

    def nextResourceUpdateBatch(self):  # noqa: N802 - mirrors QRhi API
        return self.batch


class _FakeRenderTarget:
    def __init__(self, width: int = 400, height: int = 300) -> None:
        self._size = QSize(width, height)

    def pixelSize(self):  # noqa: N802 - mirrors QRhi API
        return self._size


class _FakeCommandBuffer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object | tuple[object, ...]]] = []

    def resourceUpdate(self, batch):  # noqa: N802 - mirrors QRhi API
        self.calls.append(("resourceUpdate", batch))

    def beginPass(self, render_target, clear_color, depth_stencil):  # noqa: N802
        self.calls.append(("beginPass", (render_target, clear_color, depth_stencil)))

    def setGraphicsPipeline(self, pipeline):  # noqa: N802
        self.calls.append(("pipeline", pipeline))

    def setShaderResources(self, bindings):  # noqa: N802
        self.calls.append(("shaderResources", bindings))

    def setViewport(self, viewport):  # noqa: N802
        self.calls.append(("viewport", viewport))

    def setVertexInput(self, start_binding, bindings):  # noqa: N802
        self.calls.append(("vertexInput", (start_binding, bindings)))

    def draw(self, vertex_count):  # noqa: N802
        self.calls.append(("draw", vertex_count))

    def endPass(self):  # noqa: N802
        self.calls.append(("endPass", ()))


@pytest.mark.parametrize("format_name", ["Format_NV12", "Format_P010"])
def test_windows_preview_owns_both_planes_and_updates_bindings_once(monkeypatch, format_name):
    monkeypatch.setattr(rhi_image_renderer, "sys", SimpleNamespace(platform="win32"))
    renderer = RhiImageRenderer()
    renderer._profile_scope = "long_press_preview"
    renderer._rhi = _FakeTextureRhi()
    renderer._rebuild_srb = Mock(return_value=True)
    fmt = QVideoFrameFormat(QSize(8, 4), getattr(QVideoFrameFormat.PixelFormat, format_name))
    frame = QVideoFrame(fmt)
    assert frame.map(QVideoFrame.MapMode.WriteOnly)
    expected = []
    for plane, height in enumerate((4, 2)):
        value = bytes([32 + plane]) * (frame.bytesPerLine(plane) * height)
        frame.bits(plane)[:len(value)] = value
        expected.append(value)
    frame.unmap()

    renderer.upload_video_frame(frame)
    assert frame.map(QVideoFrame.MapMode.WriteOnly)
    for plane, value in enumerate(expected):
        frame.bits(plane)[:len(value)] = bytes(len(value))
    frame.unmap()
    assert isinstance(renderer._pending_video_planes["y_data"], QByteArray)
    assert bytes(renderer._pending_video_planes["y_data"]) == expected[0]
    assert bytes(renderer._pending_video_planes["uv_data"]) == expected[1]

    updates = _FakeResourceUpdateBatch()
    renderer._flush_pending_texture_uploads(updates)
    renderer._rebuild_srb.assert_called_once_with()
    assert [texture for texture, _ in updates.texture_uploads] == [renderer._tex_y, renderer._tex_uv]
    assert renderer._pending_video_planes is None


def test_failed_uv_allocation_keeps_the_bound_plane_pair():
    renderer = RhiImageRenderer()
    renderer._tex_y = old_y = _FakeTexture(QSize(2, 2))
    renderer._tex_uv = old_uv = _FakeTexture(QSize(1, 1))
    renderer._tex_y_fmt = QRhiTexture.Format.R8
    renderer._tex_uv_fmt = QRhiTexture.Format.RG8
    created_y = _FakeTexture(QSize(8, 4))
    renderer._create_texture = Mock(side_effect=[created_y, RuntimeError("could not allocate UV")])
    renderer._rebuild_srb = Mock()
    with pytest.raises(RuntimeError, match="could not allocate UV"):
        renderer._allocate_video_plane_pair((
            ("_tex_y", "_tex_y_fmt", QSize(8, 4), QRhiTexture.Format.R16, None),
            ("_tex_uv", "_tex_uv_fmt", QSize(4, 2), QRhiTexture.Format.RG16, None),
        ))
    assert (renderer._tex_y, renderer._tex_uv) == (old_y, old_uv)
    assert not old_y.destroyed and not old_uv.destroyed
    assert created_y.destroyed
    renderer._rebuild_srb.assert_not_called()


def test_warming_a_resident_rhi_texture_refreshes_its_lru_position() -> None:
    renderer = RhiImageRenderer()
    renderer._still_textures["stale"] = (object(), 1)
    renderer._still_textures["previous"] = (object(), 1)
    renderer._still_textures["current"] = (object(), 1)

    assert renderer.warm_still_texture("previous", _image()) is False

    assert tuple(renderer._still_textures) == ("stale", "current", "previous")


def test_rhi_evicts_old_texture_before_allocating_different_storage() -> None:
    renderer = RhiImageRenderer()
    stale = _FakeTexture()
    previous = _FakeTexture()
    current = _FakeTexture()
    renderer._still_textures["stale"] = (stale, 64)
    renderer._still_textures["previous"] = (previous, 64)
    renderer._still_textures["current"] = (current, 64)
    renderer._active_still_key = "current"

    renderer._evict_before_still_allocation(
        incoming_bytes=64,
        resident_bytes=192,
    )

    assert stale.destroyed is True
    assert previous.destroyed is False
    assert current.destroyed is False
    assert tuple(renderer._still_textures) == ("previous", "current")


def test_rhi_tracks_mipmap_availability_per_texture_source() -> None:
    renderer = RhiImageRenderer()

    renderer.upload_still_texture("still", _image())
    assert renderer._texture_uses_mipmaps is False

    renderer._still_textures.clear()
    renderer.upload_texture(_image())
    assert renderer._texture_uses_mipmaps is True


@pytest.mark.parametrize("planar", [False, True])
def test_preview_close_releases_media_and_preserves_bindable_placeholders(planar):
    renderer = RhiImageRenderer()
    rgba_placeholder = renderer._placeholder_texture = _FakeTexture(QSize(2, 2))
    y_placeholder = renderer._placeholder_y_texture = _FakeTexture(QSize(2, 2))
    uv_placeholder = renderer._placeholder_uv_texture = _FakeTexture(QSize(1, 1))
    # A previous RGBA frame can still own storage when the last frame used planes.
    rgba = renderer._tex_rgba = _FakeTexture()
    y = renderer._tex_y = _FakeTexture() if planar else y_placeholder
    uv = renderer._tex_uv = _FakeTexture() if planar else uv_placeholder

    renderer.delete_texture()  # The viewer clears its frame before closing the source.
    renderer.release_video_textures()
    renderer.release_video_textures()

    assert rgba.destroyed
    assert y.destroyed is planar
    assert uv.destroyed is planar
    assert not any(texture.destroyed for texture in (rgba_placeholder, y_placeholder, uv_placeholder))
    assert renderer._tex_rgba is renderer._tex_y is renderer._tex_uv is None


def test_rhi_create_failure_never_replaces_active_still_texture() -> None:
    renderer = RhiImageRenderer()
    active = _FakeTexture(QSize(8, 8))
    renderer._rhi = _FakeTextureRhi(create_result=False)  # type: ignore[assignment]
    renderer._still_textures["current"] = (active, 256)
    renderer._active_still_key = "current"
    renderer._tex_rgba = active  # type: ignore[assignment]
    renderer.upload_still_texture("replacement", _image(16, 8))

    renderer._flush_pending_texture_uploads(_FakeResourceUpdateBatch())

    result = renderer.take_still_upload_result()
    assert result == {
        "key": "replacement",
        "activate": True,
        "success": False,
        "reason": "create_failed",
    }
    assert renderer._active_still_key == "current"
    assert renderer._tex_rgba is active
    assert tuple(renderer._still_textures) == ("current",)
    assert active.destroyed is False


@pytest.mark.parametrize("create_result", [True, False])
def test_still_preparation_resolves_dimensions_before_viewer_framing(create_result) -> None:
    renderer = RhiImageRenderer()
    active = _FakeTexture(QSize(8, 8))
    fake_rhi = _FakeTextureRhi(create_result=create_result)
    updates = _FakeResourceUpdateBatch()
    fake_rhi.nextResourceUpdateBatch = lambda: updates
    renderer._rhi = fake_rhi
    renderer._still_textures["current"] = (active, 256)
    renderer._active_still_key = "current"
    renderer._tex_rgba = active
    renderer.upload_still_texture("replacement", _image(16, 8))
    assert renderer.texture_size() == (16, 8)

    command_buffer = Mock()
    renderer.prepare_still_upload(command_buffer)

    command_buffer.resourceUpdate.assert_called_once_with(updates)
    assert renderer.texture_size() == ((16, 8) if create_result else (8, 8))
    result = renderer.take_still_upload_result()
    assert result is not None and result["success"] is create_result
    assert renderer.has_texture()
    assert renderer._pending_still is None


def test_rhi_prefetch_drops_when_only_visible_texture_blocks_budget() -> None:
    renderer = RhiImageRenderer()
    active = _FakeTexture(QSize(8, 8))
    renderer._rhi = _FakeTextureRhi()  # type: ignore[assignment]
    renderer._still_budget_bytes = 256
    renderer._still_textures["current"] = (active, 256)
    renderer._active_still_key = "current"
    assert renderer.warm_still_texture("next", _image(8, 8))

    renderer._flush_pending_texture_uploads(_FakeResourceUpdateBatch())

    result = renderer.take_still_upload_result()
    assert result is not None and result["success"] is False
    assert tuple(renderer._still_textures) == ("current",)
    assert active.destroyed is False


def test_rhi_foreground_never_overwrites_same_size_active_storage() -> None:
    renderer = RhiImageRenderer()
    active = _FakeTexture(QSize(8, 8))
    fake_rhi = _FakeTextureRhi()
    updates = _FakeResourceUpdateBatch()
    renderer._rhi = fake_rhi  # type: ignore[assignment]
    renderer._still_budget_bytes = 256
    renderer._still_textures["current"] = (active, 256)
    renderer._active_still_key = "current"
    renderer._tex_rgba = active  # type: ignore[assignment]
    renderer.upload_still_texture("replacement", _image(8, 8))

    renderer._flush_pending_texture_uploads(updates)

    assert fake_rhi.new_texture_calls == 0
    assert updates.texture_uploads == []
    assert tuple(renderer._still_textures) == ("current",)
    assert renderer._active_still_key == "current"
    assert renderer._tex_rgba is active
    assert active.destroyed is False
    result = renderer.take_still_upload_result()
    assert result is not None and result["reason"] == "residency_budget"


def test_rhi_failed_reused_neighbor_is_removed_from_residency() -> None:
    renderer = RhiImageRenderer()
    active = _FakeTexture(QSize(8, 8))
    neighbor = _FakeTexture(QSize(8, 8))
    renderer._rhi = _FakeTextureRhi()  # type: ignore[assignment]
    renderer._still_budget_bytes = 512
    renderer._still_textures["current"] = (active, 256)
    renderer._still_textures["neighbor"] = (neighbor, 256)
    renderer._active_still_key = "current"
    renderer._tex_rgba = active  # type: ignore[assignment]
    renderer.upload_still_texture("replacement", _image(8, 8))

    renderer._flush_pending_texture_uploads(_FailingResourceUpdateBatch())

    assert tuple(renderer._still_textures) == ("current",)
    assert renderer._active_still_key == "current"
    assert renderer._tex_rgba is active
    assert active.destroyed is False
    assert neighbor.destroyed is True
    result = renderer.take_still_upload_result()
    assert result is not None and result["reason"] == "upload_failed"


def test_overlay_buffer_creation_failure_leaves_no_stale_buffer() -> None:
    renderer = RhiImageRenderer()
    buffer = _FakeBuffer(create_result=False)
    renderer._rhi = _FakeRhi(buffer)  # type: ignore[assignment]

    assert renderer._ensure_overlay_buffer(64) is False
    assert renderer._overlay_vbuf is None
    assert renderer._overlay_vbuf_capacity == 0
    assert buffer.destroyed is True


def test_overlay_buffer_reuses_existing_capacity() -> None:
    renderer = RhiImageRenderer()
    buffer = _FakeBuffer(create_result=True)
    fake_rhi = _FakeRhi(buffer)
    renderer._rhi = fake_rhi  # type: ignore[assignment]

    assert renderer._ensure_overlay_buffer(64) is True
    assert renderer._overlay_vbuf is buffer
    assert renderer._overlay_vbuf_capacity >= 4096

    assert renderer._ensure_overlay_buffer(32) is True
    assert fake_rhi.new_buffer_calls == 1
    assert buffer.create_calls == 1


def test_overlay_vertices_reject_non_finite_rect_values() -> None:
    vertices = RhiImageRenderer._build_overlay_vertices(
        view_width=400.0,
        view_height=300.0,
        crop_rect={"left": 10.0, "top": math.nan, "right": 200.0, "bottom": 220.0},
        faded=False,
    )

    assert vertices == []


def test_overlay_vertices_clamp_to_viewport() -> None:
    vertices = RhiImageRenderer._build_overlay_vertices(
        view_width=400.0,
        view_height=300.0,
        crop_rect={"left": -50.0, "top": 30.0, "right": 450.0, "bottom": 260.0},
        faded=False,
    )

    assert vertices
    assert all(math.isfinite(value) for value in vertices)
    assert all(-1.0 <= value <= 1.0 for value in vertices[0::6])
    assert all(-1.0 <= value <= 1.0 for value in vertices[1::6])


def test_overlay_vertices_accept_swapped_rect_edges() -> None:
    vertices = RhiImageRenderer._build_overlay_vertices(
        view_width=400.0,
        view_height=300.0,
        crop_rect={"left": 300.0, "top": 240.0, "right": 80.0, "bottom": 60.0},
        faded=True,
    )

    assert vertices
    assert all(math.isfinite(value) for value in vertices)


def test_overlay_vertices_active_draws_border_corners_and_edge_handles() -> None:
    vertices = RhiImageRenderer._build_overlay_vertices(
        view_width=400.0,
        view_height=300.0,
        crop_rect={"left": 100.0, "top": 75.0, "right": 300.0, "bottom": 225.0},
        faded=False,
    )

    # 4 mask quads + 4 border quads + 4 corner handles + 4 edge handles.
    assert len(vertices) // 6 == 16 * 6
    colours = [tuple(vertices[index + 2:index + 6]) for index in range(0, len(vertices), 6)]
    assert colours.count((0.0, 0.0, 0.0, 0.55)) == 4 * 6
    assert colours.count((1.0, 0.85, 0.2, 1.0)) == 12 * 6


def test_overlay_vertices_faded_hides_yellow_handles() -> None:
    vertices = RhiImageRenderer._build_overlay_vertices(
        view_width=400.0,
        view_height=300.0,
        crop_rect={"left": 100.0, "top": 75.0, "right": 300.0, "bottom": 225.0},
        faded=True,
    )

    assert len(vertices) // 6 == 4 * 6
    colours = [tuple(vertices[index + 2:index + 6]) for index in range(0, len(vertices), 6)]
    assert set(colours) == {(0.0, 0.0, 0.0, 1.0)}


def test_render_rebinds_overlay_shader_resources(monkeypatch) -> None:
    renderer = RhiImageRenderer()
    main_pipeline = object()
    overlay_pipeline = object()
    main_bindings = object()
    overlay_bindings = object()
    main_vbuf = object()
    overlay_vbuf = object()
    fake_rhi = _FakeRenderRhi()
    fake_cb = _FakeCommandBuffer()

    renderer._rhi = fake_rhi  # type: ignore[assignment]
    renderer._pipeline = main_pipeline  # type: ignore[assignment]
    renderer._overlay_pipeline = overlay_pipeline  # type: ignore[assignment]
    renderer._srb = main_bindings  # type: ignore[assignment]
    renderer._overlay_srb = overlay_bindings  # type: ignore[assignment]
    renderer._vbuf = main_vbuf  # type: ignore[assignment]
    renderer._overlay_vbuf = overlay_vbuf  # type: ignore[assignment]
    renderer._overlay_vbuf_capacity = 4096
    monkeypatch.setattr(renderer, "_flush_pending_texture_uploads", lambda batch: None)
    monkeypatch.setattr(renderer, "_update_uniforms", lambda batch, **kwargs: None)

    renderer.render(
        cb=fake_cb,
        render_target=_FakeRenderTarget(),
        clear_color=QColor(0, 0, 0),
        view_width=400.0,
        view_height=300.0,
        scale=1.0,
        pan=QPointF(0.0, 0.0),
        adjustments={},
        crop_rect={"left": 100.0, "top": 75.0, "right": 300.0, "bottom": 225.0},
    )

    pipeline_calls = [value for name, value in fake_cb.calls if name == "pipeline"]
    bindings_calls = [value for name, value in fake_cb.calls if name == "shaderResources"]
    draw_calls = [value for name, value in fake_cb.calls if name == "draw"]

    assert pipeline_calls == [main_pipeline, overlay_pipeline]
    assert bindings_calls == [main_bindings, overlay_bindings]
    assert draw_calls == [6, 16 * 6]
    assert len(fake_rhi.batch.dynamic_updates) == 1

    overlay_pipeline_index = fake_cb.calls.index(("pipeline", overlay_pipeline))
    overlay_bindings_index = fake_cb.calls.index(("shaderResources", overlay_bindings))
    overlay_draw_index = fake_cb.calls.index(("draw", 16 * 6))
    assert overlay_pipeline_index < overlay_bindings_index < overlay_draw_index
