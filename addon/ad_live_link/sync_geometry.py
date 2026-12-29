"""L2 syncer for evaluated mesh geometry and mailbox writes (topic: render_geometry)."""

from __future__ import annotations

from time import perf_counter
import zlib

from .extractor import (
    collect_mesh_update,
    collect_mesh_vertices_update,
    extract_vertex_weights,
    fast_value_signature,
    mesh_update_byte_size,
    mesh_vertices_byte_size,
)


class RenderGeometrySyncer:
    """Extracts evaluated mesh geometry directly into per-mesh shared memory mailboxes."""

    def __init__(self) -> None:
        self.mesh_topologies: dict[str, tuple[int, int, int]] = {}
        self.mesh_scratch: dict[str, dict] = {}
        self.mesh_mat_hashes: dict[str, int] = {}
        self.mesh_uv_hashes: dict[str, tuple[str, int, int] | None] = {}
        self.mesh_payload_hashes: dict[str, tuple] = {}
        self.sculpt_payload_hashes: dict[str, tuple] = {}
        self.suppressed_mesh_echoes: dict[int, float] = {}
        self._diff_scratch_buf = bytearray()

    def clear_caches(self) -> None:
        self.mesh_topologies.clear()
        self.mesh_scratch.clear()
        self.mesh_mat_hashes.clear()
        self.mesh_uv_hashes.clear()
        self.mesh_payload_hashes.clear()
        self.sculpt_payload_hashes.clear()

    def prepare_for_history_transition(self) -> None:
        """Drop pointer-keyed echo state while retaining UUID-keyed topology and payload hashes."""
        self.mesh_scratch.clear()
        self.suppressed_mesh_echoes.clear()

    def reset(self) -> None:
        self.mesh_topologies.clear()
        self.mesh_scratch.clear()
        self.mesh_mat_hashes.clear()
        self.mesh_uv_hashes.clear()
        self.mesh_payload_hashes.clear()
        self.sculpt_payload_hashes.clear()
        self.suppressed_mesh_echoes.clear()

    def suppress_echo(self, mesh_ptr: int, duration: float = 0.25) -> None:
        self.suppressed_mesh_echoes[mesh_ptr] = perf_counter() + duration

    def prune_expired_echoes(self, now: float) -> None:
        if not self.suppressed_mesh_echoes:
            return
        expired = [ptr for ptr, deadline in self.suppressed_mesh_echoes.items() if deadline < now]
        for ptr in expired:
            self.suppressed_mesh_echoes.pop(ptr, None)

    def consume_echoes(self, ptrs: set[int]) -> None:
        for ptr in ptrs:
            self.suppressed_mesh_echoes.pop(ptr, None)

    def is_echo_suppressed(self, mesh_ptr: int) -> bool:
        return mesh_ptr in self.suppressed_mesh_echoes

    @staticmethod
    def _vertex_group_names(owner_obj) -> list[str]:
        if owner_obj is None:
            return []
        vgroups = getattr(owner_obj, "vertex_groups", None)
        if not vgroups:
            return []
        return [str(vg.name) for vg in vgroups]

    def collect_mesh_payload(
        self,
        control,
        mesh_uuid: str,
        evaluated_mesh,
        *,
        vertices_only: bool = False,
        owner_obj=None,
        check_unchanged: bool = False,
        sculpt_dedup: bool = False,
        record_hash: bool = True,
    ):
        """Fill this mesh's mailbox block directly (zero-copy) and return (metadata, payload view).

        Full mesh updates (``MESH_UPDATE``) and vertex-only fast-path updates
        (``MESH_VERTICES_UPDATE``) use separate mailbox keys (``mesh_uuid`` vs
        ``f"{mesh_uuid}:verts"``) so a vertex-only write can never supersede an
        in-flight full topology update in the same seqlock sequence space.
        ``vertices_only=True`` carries positions only; normals are recomputed on the
        client (or refreshed by a subsequent full ``MESH_UPDATE``).

        When ``check_unchanged=True`` (or ``sculpt_dedup=True``), extraction runs into a
        reusable staging buffer first so unchanged frames never advance the mailbox
        seqlock sequence without emitting a matching control event.
        """
        topology = (
            len(evaluated_mesh.vertices),
            len(evaluated_mesh.loops),
            len(evaluated_mesh.polygons),
        )
        mailbox_key = f"{mesh_uuid}:verts" if vertices_only else mesh_uuid
        if vertices_only:
            size = mesh_vertices_byte_size(evaluated_mesh)
            vertex_weights = None
        else:
            vertex_weights = extract_vertex_weights(evaluated_mesh, self._vertex_group_names(owner_obj))
            size = mesh_update_byte_size(evaluated_mesh, vertex_weights=vertex_weights)

        use_stage_check = (
            (check_unchanged and not vertices_only and mesh_uuid in self.mesh_payload_hashes)
            or sculpt_dedup
        )
        if use_stage_check:
            if len(self._diff_scratch_buf) < size:
                self._diff_scratch_buf = bytearray(size)
            stage_view = memoryview(self._diff_scratch_buf)[:size]
            if vertices_only:
                metadata, payload = collect_mesh_vertices_update(mesh_uuid, evaluated_mesh, target=stage_view)
            else:
                metadata, payload = collect_mesh_update(
                    mesh_uuid,
                    evaluated_mesh,
                    target=stage_view,
                    scratch=self.mesh_scratch.setdefault(mesh_uuid, {}),
                    vertex_weights=vertex_weights,
                )
            crc = zlib.crc32(payload)
            if sculpt_dedup and payload:
                sculpt_sig = (topology, crc)
                if self.sculpt_payload_hashes.get(mesh_uuid) == sculpt_sig:
                    return None, None
                self.sculpt_payload_hashes[mesh_uuid] = sculpt_sig
            if check_unchanged and not vertices_only and mesh_uuid in self.mesh_payload_hashes:
                payload_sig = (topology, size, crc, fast_value_signature(metadata))
                if payload_sig == self.mesh_payload_hashes.get(mesh_uuid):
                    return None, None
            handle = control.mailboxes.begin_write(mailbox_key, size)
            try:
                handle.view[:] = payload
            except BaseException:
                handle.abort()
                raise
            metadata["shared_memory"] = handle.commit()
            if record_hash and not vertices_only:
                self.mesh_payload_hashes[mesh_uuid] = (
                    topology,
                    size,
                    crc,
                    fast_value_signature(metadata),
                )
            return metadata, payload

        handle = control.mailboxes.begin_write(mailbox_key, size)
        try:
            if vertices_only:
                metadata, payload = collect_mesh_vertices_update(mesh_uuid, evaluated_mesh, target=handle.view)
            else:
                metadata, payload = collect_mesh_update(
                    mesh_uuid,
                    evaluated_mesh,
                    target=handle.view,
                    scratch=self.mesh_scratch.setdefault(mesh_uuid, {}),
                    vertex_weights=vertex_weights,
                )
        except BaseException:
            handle.abort()
            raise
        if record_hash and not vertices_only:
            self.mesh_payload_hashes[mesh_uuid] = (
                topology,
                size,
                zlib.crc32(payload),
                fast_value_signature(metadata),
            )
        metadata["shared_memory"] = handle.commit()
        return metadata, payload

    @staticmethod
    def mesh_material_index_hash(mesh) -> int:
        poly_count = len(mesh.polygons)
        if poly_count == 0:
            return 0
        try:
            from array import array

            mat_ids = array("I", [0]) * poly_count
            mesh.polygons.foreach_get("material_index", mat_ids)
            return zlib.crc32(mat_ids.tobytes())
        except Exception:
            return 0

    @staticmethod
    def _has_user_mesh_attributes(obj) -> bool:
        mesh = getattr(obj, "data", None)
        attrs = getattr(mesh, "attributes", None) if mesh is not None else None
        if not attrs:
            return False
        for attr in attrs:
            name = str(getattr(attr, "name", "") or "")
            if name and not name.startswith(".") and name not in {"position", "material_index", "UVMap"}:
                return True
        return False

    @staticmethod
    def _active_uv_hash(mesh) -> tuple[str, int, int] | None:
        """Lightweight fingerprint of the active UV layer coordinates (EDIT fast path guard)."""
        uv_layers = getattr(mesh, "uv_layers", None)
        if not uv_layers:
            return None
        layer = getattr(uv_layers, "active", None)
        if layer is None:
            return None
        from array import array

        uv_prop = getattr(layer, "uv", None)
        data = uv_prop if uv_prop is not None else getattr(layer, "data", None)
        if data is None:
            return None
        count = len(data) * 2
        layer_name = str(getattr(layer, "name", "") or "")
        if count == 0:
            return (layer_name, 0, 0)
        buf = array("f", [0.0]) * count
        try:
            if uv_prop is not None:
                data.foreach_get("vector", buf)
            else:
                data.foreach_get("uv", buf)
        except Exception:
            return None
        return (layer_name, count, zlib.crc32(buf.tobytes()))

    def extract_for_single_object(
        self,
        control,
        obj,
        evaluated_obj,
        mesh_uuid: str,
        *,
        mode_category: str,
        in_non_object_mode: bool,
        in_sculpt_mode: bool,
        active_obj,
        materials_changed: bool,
        depsgraph=None,
    ) -> tuple[str, dict | None, memoryview | bytes | None]:
        """Extract geometry for the single-instance fast path.

        Returns (status, metadata, payload) where status is one of:
        'ok', 'empty', or 'unchanged'.
        """
        use_original_mesh = (
            obj.type == "MESH"
            and in_sculpt_mode
            and obj == active_obj
            and not obj.modifiers
            and obj.data.shape_keys is None
        )
        empty_mesh = False
        metadata = None
        payload = None
        topology = None

        sculpt_dedup = in_sculpt_mode or mode_category == "PAINT"

        if use_original_mesh:
            source_mesh = obj.data
            topology = (
                len(source_mesh.vertices),
                len(source_mesh.loops),
                len(source_mesh.polygons),
            )
            if topology == self.mesh_topologies.get(mesh_uuid):
                metadata, payload = self.collect_mesh_payload(
                    control, mesh_uuid, source_mesh, vertices_only=True, sculpt_dedup=sculpt_dedup
                )
            else:
                metadata, payload = self.collect_mesh_payload(
                    control, mesh_uuid, source_mesh, owner_obj=obj, sculpt_dedup=sculpt_dedup
                )
                self.mesh_topologies[mesh_uuid] = topology
        else:
            cached_topology = self.mesh_topologies.get(mesh_uuid)
            try_light_mesh = (
                obj.type == "MESH"
                and mode_category in {"EDIT", "SCULPT", "POSE"}
                and cached_topology is not None
                and not materials_changed
                and not (
                    mode_category == "EDIT"
                    and (len(getattr(obj, "vertex_groups", ()) or ()) > 0 or self._has_user_mesh_attributes(obj))
                )
            )
            preserve_layers = (not try_light_mesh) and (depsgraph is not None)
            evaluated_mesh = (
                evaluated_obj.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
                if preserve_layers
                else evaluated_obj.to_mesh()
            )
            need_full_mesh = False
            try:
                if evaluated_mesh is None or len(evaluated_mesh.vertices) == 0:
                    empty_mesh = True
                else:
                    topology = (
                        len(evaluated_mesh.vertices),
                        len(evaluated_mesh.loops),
                        len(evaluated_mesh.polygons),
                    )
                    mat_hash = (
                        self.mesh_material_index_hash(evaluated_mesh)
                        if (mode_category == "EDIT" and len(obj.material_slots) > 1)
                        else None
                    )
                    mat_assign_changed = (
                        mat_hash is not None
                        and self.mesh_mat_hashes.get(mesh_uuid) != mat_hash
                    )
                    uv_hash = (
                        self._active_uv_hash(evaluated_mesh)
                        if (mode_category == "EDIT" and try_light_mesh)
                        else None
                    )
                    uv_hash_unavailable = (
                        mode_category == "EDIT"
                        and try_light_mesh
                        and getattr(getattr(evaluated_mesh, "uv_layers", None), "active", None) is not None
                        and uv_hash is None
                    )
                    uv_changed = (
                        mode_category == "EDIT"
                        and try_light_mesh
                        and uv_hash != self.mesh_uv_hashes.get(mesh_uuid)
                    )
                    if (
                        try_light_mesh
                        and topology == cached_topology
                        and not mat_assign_changed
                        and not uv_changed
                        and not uv_hash_unavailable
                    ):
                        # Positions-only fast path; normals are recomputed on the client.
                        metadata, payload = self.collect_mesh_payload(
                            control, mesh_uuid, evaluated_mesh, vertices_only=True, sculpt_dedup=sculpt_dedup
                        )
                    elif try_light_mesh:
                        need_full_mesh = True
                    else:
                        metadata, payload = self.collect_mesh_payload(
                            control, mesh_uuid, evaluated_mesh, owner_obj=obj, sculpt_dedup=sculpt_dedup
                        )
                        self.mesh_topologies[mesh_uuid] = topology
                        if mat_hash is not None:
                            self.mesh_mat_hashes[mesh_uuid] = mat_hash
                        if mode_category == "EDIT":
                            self.mesh_uv_hashes[mesh_uuid] = self._active_uv_hash(evaluated_mesh)
            finally:
                evaluated_obj.to_mesh_clear()

            if need_full_mesh:
                evaluated_mesh = (
                    evaluated_obj.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
                    if depsgraph is not None
                    else evaluated_obj.to_mesh()
                )
                try:
                    if evaluated_mesh is None or len(evaluated_mesh.vertices) == 0:
                        empty_mesh = True
                    else:
                        topology = (
                            len(evaluated_mesh.vertices),
                            len(evaluated_mesh.loops),
                            len(evaluated_mesh.polygons),
                        )
                        metadata, payload = self.collect_mesh_payload(
                            control, mesh_uuid, evaluated_mesh, owner_obj=obj, sculpt_dedup=sculpt_dedup
                        )
                        self.mesh_topologies[mesh_uuid] = topology
                        if mode_category == "EDIT" and len(obj.material_slots) > 1:
                            self.mesh_mat_hashes[mesh_uuid] = self.mesh_material_index_hash(evaluated_mesh)
                        if mode_category == "EDIT":
                            self.mesh_uv_hashes[mesh_uuid] = self._active_uv_hash(evaluated_mesh)
                finally:
                    evaluated_obj.to_mesh_clear()

        if empty_mesh:
            return "empty", None, None

        if metadata is None:
            return "unchanged", None, None

        return "ok", metadata, payload

    def extract_for_instance(
        self,
        control,
        original_obj,
        evaluated_obj,
        mesh_uuid: str,
        *,
        in_sculpt_mode: bool,
        active_obj,
        depsgraph=None,
        check_unchanged: bool = False,
    ) -> tuple[str, dict | None, memoryview | bytes | None]:
        """Extract full geometry for an evaluated depsgraph instance.

        Returns (status, metadata, payload) where status is 'ok', 'empty', or 'unchanged'.
        """
        use_original_mesh = (
            original_obj.type == "MESH"
            and not original_obj.modifiers
            and original_obj.data is not None
            and original_obj.data.shape_keys is None
            and (check_unchanged or (in_sculpt_mode and original_obj == active_obj))
        )
        if use_original_mesh:
            source_mesh = original_obj.data
            if len(source_mesh.vertices) == 0:
                return "empty", None, None
            topology = (
                len(source_mesh.vertices),
                len(source_mesh.loops),
                len(source_mesh.polygons),
            )
            metadata, payload = self.collect_mesh_payload(
                control,
                mesh_uuid,
                source_mesh,
                owner_obj=original_obj,
                check_unchanged=check_unchanged,
                record_hash=True,
            )
            self.mesh_topologies[mesh_uuid] = topology
            if metadata is None:
                return "unchanged", None, None
            return "ok", metadata, payload

        evaluated_mesh = (
            evaluated_obj.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
            if depsgraph is not None
            else evaluated_obj.to_mesh()
        )
        try:
            if evaluated_mesh is None or len(evaluated_mesh.vertices) == 0:
                return "empty", None, None
            topology = (
                len(evaluated_mesh.vertices),
                len(evaluated_mesh.loops),
                len(evaluated_mesh.polygons),
            )
            metadata, payload = self.collect_mesh_payload(
                control,
                mesh_uuid,
                evaluated_mesh,
                owner_obj=original_obj,
                check_unchanged=check_unchanged,
                record_hash=True,
            )
            self.mesh_topologies[mesh_uuid] = topology
            if metadata is None:
                return "unchanged", None, None
            return "ok", metadata, payload
        finally:
            evaluated_obj.to_mesh_clear()

    def prune_stale_meshes(self, control, active_meshes: set[str]) -> None:
        stale_meshes = set(self.mesh_topologies) - active_meshes
        for mesh_uuid in stale_meshes:
            self.mesh_topologies.pop(mesh_uuid, None)
            self.mesh_scratch.pop(mesh_uuid, None)
            self.mesh_mat_hashes.pop(mesh_uuid, None)
            self.mesh_uv_hashes.pop(mesh_uuid, None)
            self.mesh_payload_hashes.pop(mesh_uuid, None)
            self.sculpt_payload_hashes.pop(mesh_uuid, None)
            control.publish({"event": "MESH_DELETE", "mesh_uuid": mesh_uuid})
