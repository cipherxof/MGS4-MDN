import os
import re
import math
import bpy
import mathutils
import numpy as np
from bpy_extras.io_utils import ExportHelper
from bpy.props import StringProperty, EnumProperty, BoolProperty, IntProperty
from bpy.types import Operator, Panel
from mgs4_mdn_shared import *

bl_info = {
    "name": "Metal Gear Solid 4 MDN Export",
    "author": "cipherxof",
    "version": (1, 1, 0),
    "blender": (4, 3, 2),
    "location": "File > Export > MGS4 MDN (.mdn)",
    "description": "Export MGS4 MDN format",
    "category": "Import-Export",
}

MODEL_EXPORT_SCALE = 1.0
MAX_FACE_INDICES = 2049     # of one MDN_Face, larger groups of faces are split

def blender_to_game(vector):
    return mathutils.Vector((vector.x, vector.z, 0.0 - vector.y))       # never -0.0

def is_old_import(mesh_obj):
    """Imported by version 1.0: the vertex groups are named after the wrong bones, in the way that the old
    export expected. They still have to come out right."""
    return "skinned_bones" in mesh_obj and "mdn_meshFlag" not in mesh_obj

def faces_against_normals(mesh_obj):
    """Version 1.0 also imported faces inside out. New meshes and new imports have them the right way."""
    if "mdn_meshFlag" in mesh_obj:
        return False
    mesh = mesh_obj.data
    faces = np.empty(len(mesh.polygons) * 3, dtype=np.float32)
    mesh.polygons.foreach_get('normal', faces)
    starts = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get('loop_start', starts)
    agreement = np.sign((faces.reshape(-1, 3) * get_corner_normals(mesh)[starts]).sum(1))
    return agreement.sum() < 0

def get_vertex_weights(vertex, group_bones):
    """Up to four (bone number, weight as byte), in Blender's order. The bytes add up to 255."""
    weights = [(group_bones[g.group], g.weight) for g in vertex.groups if g.group in group_bones]
    if len(weights) > 4:
        weights = sorted(weights, key=lambda x: x[1], reverse=True)[:4]
    total_weight = sum(w for _, w in weights)
    if not total_weight:
        return []

    values = [int(w / total_weight * 255 + 0.5) for _, w in weights]
    values[values.index(max(values))] += 255 - sum(values)
    return [(bone, value) for (bone, _), value in zip(weights, values)]

class SkinTable:
    """The lists of bones that meshes use. Meshes with the same bones share one."""
    MAX_BONES = 32

    def __init__(self):
        self.skins = []
        self.lookup = {}

    def add(self, bones, influences):
        if len(bones) > self.MAX_BONES:
            raise ValueError(f"A mesh uses {len(bones)} bones. The game allows {self.MAX_BONES}, split the mesh.")
        key = (tuple(bones), influences)
        if key not in self.lookup:
            self.lookup[key] = len(self.skins)
            self.skins.append(MDN_Skin(influences=influences, count=len(bones),
                                       boneId=list(bones) + [0] * (self.MAX_BONES - len(bones))))
        return self.lookup[key]

def write_skins(writer, skins):
    writer.pad_to_alignment(16)
    skin_offset = writer.get_offset()
    
    for skin in skins:
        skin.write(writer)
    
    return skin_offset

def collect_bones(armature_obj):
    if not armature_obj or armature_obj.type != 'ARMATURE':
        return [], {}
       
    bones = []
    bone_name_to_idx = {}
    bone_to_idx = {}
   
    for idx, bone in enumerate(armature_obj.data.bones):
        if "bone_table_index" not in bone:
            print(f"Warning: bone {bone.name} has no table index, assigning the default value")
            bone["bone_table_index"] = idx

        mdn_bone = MDN_Bone()
        mdn_bone.strcode = strcode_from_name(bone.name)
        mdn_bone.flag = 0
        mdn_bone.parent = 0xFFFFFFFF
        mdn_bone.pad = 0
       
        head = blender_to_game(armature_obj.matrix_world @ bone.head_local)
        mdn_bone.worldPos = [head.x, head.y, head.z, 1.0]
        mdn_bone.parentPos = list(mdn_bone.worldPos)
        mdn_bone.max = [0.0, 0.0, 0.0, 1.0]     # set by set_bone_bounds, stays like this without vertices
        mdn_bone.min = [0.0, 0.0, 0.0, 1.0]
       
        bones.append(mdn_bone)
        bone_name_to_idx[bone.name] = bone["bone_table_index"]
        bone_to_idx[mdn_bone.strcode] = bone["bone_table_index"]
   
    # Set up parent relationships
    for idx, bone in enumerate(armature_obj.data.bones):
        if bone.parent and bone.parent.name in bone_name_to_idx:
            parent_idx = bone_name_to_idx[bone.parent.name]
            bones[idx].parent = parent_idx
           
            parent_pos = blender_to_game(armature_obj.matrix_world @ bone.parent.head_local)
            bones[idx].parentPos = [
                bones[idx].worldPos[0] - parent_pos.x,
                bones[idx].worldPos[1] - parent_pos.y,
                bones[idx].worldPos[2] - parent_pos.z,
                1.0
            ]
    
    for idx, bone in enumerate(armature_obj.data.bones):
        if "mdn_localPosition" in bone:
            bones[idx].parentPos = [*bone["mdn_localPosition"], 1.0]

    bones.sort(key=lambda x: bone_to_idx[x.strcode])

    return bones, bone_name_to_idx

def collect_groups(meshes, armature_obj=None):
    groups = []
    mesh_to_group = {}
    group_name_to_idx = {}
    
    bone_strcodes = set()
    if armature_obj:
        for bone in armature_obj.data.bones:
            bone_strcodes.add(strcode_from_name(bone.name))

    # The groups that stand next to the exported meshes, and all groups above these meshes
    collections = {collection for mesh_obj in meshes for collection in mesh_obj.users_collection}
    used = set()
    for mesh_obj in meshes:
        parent = mesh_obj.parent
        while parent:
            used.add(parent)
            parent = parent.parent
    group_objects = [obj for obj in bpy.context.scene.objects
                     if obj.type == 'EMPTY' and obj.name.startswith("MeshGroup_")
                     and (obj in used or collections.intersection(obj.users_collection))]
    group_objects.sort(key=lambda obj: obj.get("mdn_index", len(group_objects)))

    for group_obj in group_objects:
        strcode = strcode_from_name(group_obj.name.split("_")[1])
        if strcode in bone_strcodes and "mdn_index" not in group_obj:
            continue
        
        groups.append(MDN_Group(strcode=strcode, flag=flag_from_property(group_obj, "mdn_groupFlag", 0),
                                parent=0xFFFFFFFF, pad=0))
        group_name_to_idx[group_obj.name] = len(groups) - 1
    
    for group_obj in group_objects:
        if group_obj.name in group_name_to_idx and group_obj.parent and group_obj.parent.name in group_name_to_idx:
            groups[group_name_to_idx[group_obj.name]].parent = group_name_to_idx[group_obj.parent.name]
    
    for mesh_obj in meshes:
        if mesh_obj.parent and mesh_obj.parent.type == 'EMPTY' and mesh_obj.parent.name.startswith("MeshGroup_"):
            if mesh_obj.parent.name in group_name_to_idx:
                mesh_to_group[mesh_obj] = group_name_to_idx[mesh_obj.parent.name]
                
    
    if not groups:
        default_group = MDN_Group()
        default_group.strcode = 0x696969
        default_group.flag = 0
        default_group.parent = 0xFFFFFFFF
        default_group.pad = 0
        groups.append(default_group)
        
        for mesh_obj in meshes:
            if mesh_obj not in mesh_to_group:
                mesh_to_group[mesh_obj] = 0
    
    return groups, mesh_to_group

def get_material_textures(material):
    """The hash of the texture in each slot, None for an empty one."""
    slots = [material.get(prop) for _, prop in TEXTURE_SLOTS]
    if "mdn_textureCount" in material:      # version 1.0 filled the unused slots too
        slots = [strcode if i < material["mdn_textureCount"] else None for i, strcode in enumerate(slots)]
    if not material.use_nodes:
        return slots

    def image_strcode(node_input):
        if not node_input.is_linked:
            return None
        node = node_input.links[0].from_node
        if node.type == 'NORMAL_MAP':
            return image_strcode(node.inputs['Color'])
        if node.type != 'TEX_IMAGE' or not node.image:
            return None
        return strcode_from_name(os.path.splitext(os.path.basename(node.image.filepath))[0])

    # What is connected in the material wins over the properties
    for node in material.node_tree.nodes:
        if node.type == 'BSDF_PRINCIPLED':
            for slot, name in enumerate(('Base Color', 'Normal', 'Specular IOR Level')):
                strcode = image_strcode(node.inputs[name])
                if strcode is not None:
                    slots[slot] = strcode
            break
    return slots

def create_material(material):
    """MDN_Material of a Blender material, without the texture numbers"""
    mdn_material = create_default_material(material)
    mdn_material.flag = flag_from_property(material, "mdn_flag", mdn_material.flag)
    mdn_material.colorCount = material.get("mdn_colorCount", mdn_material.colorCount)

    principled = None
    if material.use_nodes:
        principled = next((n for n in material.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if principled:
        mdn_material.diffuse_color = (*principled.inputs['Base Color'].default_value[:3],
                                      principled.inputs['Alpha'].default_value)
        mdn_material.specular_color = (principled.inputs['Specular IOR Level'].default_value,
                                       principled.inputs['Metallic'].default_value,
                                       principled.inputs['Roughness'].default_value, 1.0)
    for field in COLOR_FIELDS:
        if "mdn_" + field in material:
            setattr(mdn_material, field, tuple(material["mdn_" + field]))
    return mdn_material

class MaterialTable:
    """The materials and textures of a model. Blender materials that only differ in how their faces are drawn
    are one material in the file."""

    def __init__(self, meshes):
        found = []
        for mesh_obj in meshes:
            for slot in mesh_obj.material_slots:
                if slot.material and slot.material not in found:
                    found.append(slot.material)
        found.sort(key=lambda material: material.get("mdn_index", len(found) + 0xFFFF))

        self.materials = []
        self.textures = []
        self.indices = {}
        textures = {}
        known = {}
        for material in found:
            mdn_material = create_material(material)
            slots = get_material_textures(material)
            key = (material.get("mdn_index"), repr(mdn_material), tuple(slots))
            if key not in known:
                known[key] = len(self.materials)
                self.materials.append(mdn_material)
                mdn_material.textureCount = max((i + 1 for i, strcode in enumerate(slots) if strcode is not None), default=0)
                for (field, _), strcode in zip(TEXTURE_SLOTS, slots):
                    if strcode is None:
                        continue
                    if strcode not in textures:
                        textures[strcode] = len(self.textures)
                        self.textures.append(MDN_Texture(strcode=strcode))
                    setattr(mdn_material, field, textures[strcode])
            self.indices[material.name] = known[key]

    def index(self, material):
        if material:
            return self.indices[material.name]
        if None not in self.indices:
            self.indices[None] = len(self.materials)
            self.materials.append(MDN_Material(flag=0x50, strcode=1, colorCount=8, diffuse_color=(1.0, 1.0, 1.0, 1.0)))
        return self.indices[None]

def create_default_material(material):
    mdn_material = MDN_Material()
    mdn_material.strcode = strcode_from_name(material.name)
    mdn_material.flag = 0x50
    mdn_material.textureCount = 0
    mdn_material.colorCount = 8
    
    mdn_material.diffuseIndex = 0
    mdn_material.normalIndex = 0
    mdn_material.specularIndex = 0
    mdn_material.filterIndex = 0
    mdn_material.ambientIndex = 0
    mdn_material.specGradientIndex = 0
    mdn_material.wrinkleIndex = 0
    mdn_material.unknownIndex = 0
    
    mdn_material.diffuse_color = (1.0, 1.0, 1.0, 1.0)
    mdn_material.specular_color = (0.5, 0.5, 0.5, 1.0)
    mdn_material.unknown_color1 = (0.0, 0.0, 0.0, 1.0)
    mdn_material.unknown_color2 = (0.0, 0.0, 0.0, 1.0)
    mdn_material.unknown_color3 = (0.0, 0.0, 0.0, 1.0)
    mdn_material.unknown_color4 = (0.0, 0.0, 0.0, 1.0)
    mdn_material.unknown_color5 = (0.0, 0.0, 0.0, 1.0)
    mdn_material.unknown_color6 = (0.0, 0.0, 0.0, 1.0)
    
    return mdn_material

def get_corner_normals(mesh):
    """One normal for each corner, exactly as Blender keeps it"""
    corner_vertices = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.loops.foreach_get('vertex_index', corner_vertices)

    custom = mesh.attributes.get("custom_normal")
    if custom and custom.data_type == 'FLOAT_VECTOR' and custom.domain in {'POINT', 'CORNER'}:
        normals = np.empty(len(custom.data) * 3, dtype=np.float32)
        custom.data.foreach_get('vector', normals)
        normals = normals.reshape(-1, 3)
        return normals[corner_vertices] if custom.domain == 'POINT' else normals

    normals = np.empty(len(mesh.loops) * 3, dtype=np.float32)
    mesh.corner_normals.foreach_get('vector', normals)
    return normals.reshape(-1, 3)

def get_corner_tangents(mesh, corner_vertices, recalculate):
    """(tangent of each corner, side of its mirrored texture). Uses the tangents of the imported file,
    and calculates the ones that are missing."""
    count = len(corner_vertices)
    side = np.zeros(count, dtype=np.float32)
    imported = mesh.attributes.get("mdn_tangent")
    tangents = np.zeros((count, 3), dtype=np.float32)
    if imported and imported.data_type == 'FLOAT_VECTOR' and imported.domain == 'POINT' and not (recalculate and mesh.uv_layers):
        values = np.empty(len(imported.data) * 3, dtype=np.float32)
        imported.data.foreach_get('vector', values)
        tangents = values.reshape(-1, 3)[corner_vertices]

    missing = ~tangents.any(axis=1)
    if missing.any() and mesh.uv_layers:
        try:
            mesh.calc_tangents()
        except RuntimeError as error:       # faces with more than four corners
            print(f"Warning: no tangents for {mesh.name}: {error}")
            return tangents, side
        values = np.empty(count * 3, dtype=np.float32)
        mesh.loops.foreach_get('tangent', values)
        tangents = np.where(missing[:, None], values.reshape(-1, 3), tangents)
        mesh.loops.foreach_get('bitangent_sign', side)
        side[~missing] = 0
        mesh.free_tangents()
    return tangents, side

class MeshData:
    """A Blender mesh the way the game stores it: one position, normal, color and set of UVs for each vertex."""

    def __init__(self, mesh_obj, bone_name_to_idx, skin_table, recalculate_tangents=False):
        mesh = mesh_obj.data
        mesh.calc_loop_triangles()
        corner_count = len(mesh.loops)
        corner_vertices = np.empty(corner_count, dtype=np.int32)
        mesh.loops.foreach_get('vertex_index', corner_vertices)

        positions = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
        mesh.vertices.foreach_get('co', positions)
        positions = positions.reshape(-1, 3)
        normals = get_corner_normals(mesh)
        tangents, side = None, None
        if mesh_obj.get("mdn_tangents", True) and (mesh.uv_layers or "mdn_tangent" in mesh.attributes):
            tangents, side = get_corner_tangents(mesh, corner_vertices, recalculate_tangents)

        # Untouched numbers stay exactly as they are
        matrix = np.array(mesh_obj.matrix_world, dtype=np.float64)
        if not np.array_equal(matrix, np.eye(4)):
            turn = matrix[:3, :3]
            positions = (positions @ turn.T + matrix[:3, 3]).astype(np.float32)
            normals = normalize_rows(normals @ np.linalg.inv(turn)).astype(np.float32)
            if tangents is not None:
                tangents = normalize_rows(tangents @ turn.T).astype(np.float32)
        scale = MODEL_EXPORT_SCALE * bpy.context.scene.unit_settings.scale_length
        if scale != 1.0:
            positions = positions * np.float32(scale)

        uvs = []
        for uv_layer in mesh.uv_layers[:6]:
            uv = np.empty(corner_count * 2, dtype=np.float32)
            uv_layer.data.foreach_get('uv', uv)
            uv = uv.reshape(-1, 2) * np.array([1, -1], dtype=np.float32)
            uvs.append(np.clip(uv, -65504, 65504).astype(np.float16))

        colors = None
        color_layer = mesh.color_attributes.get("Col") or mesh.color_attributes.active_color
        if color_layer and color_layer.domain in {'POINT', 'CORNER'}:
            colors = np.empty(len(color_layer.data) * 4, dtype=np.float32)
            color_layer.data.foreach_get('color_srgb', colors)
            colors = np.rint(np.clip(colors.reshape(-1, 4), 0, 1) * 255).astype(np.uint8)
            if color_layer.domain == 'POINT':
                colors = colors[corner_vertices]

        # Corners become one vertex where everything is the same. The order of Blender's vertices stays.
        parts = [corner_vertices.astype('>u4').reshape(-1, 1), normals + 0.0] + [uv + np.float16(0) for uv in uvs]
        if colors is not None:
            parts.append(colors)
        if side is not None:
            parts.append(side.reshape(-1, 1))
        rows = np.concatenate([np.frombuffer(part.tobytes(), np.uint8).reshape(corner_count, part.shape[1] * part.itemsize)
                               for part in parts], 1)
        _, first, corner_to_vertex = np.unique(
            np.ascontiguousarray(rows).view(f'V{rows.shape[1]}').ravel(), return_index=True, return_inverse=True)
        order = np.lexsort((first, corner_vertices[first]))
        place = np.empty(len(order), dtype=np.int64)
        place[order] = np.arange(len(order))
        corner_to_vertex = place[corner_to_vertex.ravel()]
        first = first[order]
        if len(first) > 0xFFFF:
            raise ValueError(f"{mesh_obj.name} has {len(first)} vertices. The game allows 65535, split the mesh.")

        self.count = len(first)
        self.source_vertices = corner_vertices[first]
        self.positions = blender_to_game_array(positions[self.source_vertices])
        self.normals = blender_to_game_array(normals[first])
        self.colors = None if colors is None else colors[first]
        self.uvs = [uv[first] for uv in uvs]
        self.tangents = None
        if tangents is not None:
            total = np.zeros((self.count, 3))
            np.add.at(total, corner_to_vertex, tangents.astype(np.float64))
            single = np.bincount(corner_to_vertex, minlength=self.count) == 1
            same = np.ones(self.count, dtype=bool)
            np.logical_and.at(same, corner_to_vertex, (tangents == tangents[first][corner_to_vertex]).all(1))
            average = np.where((single | same)[:, None], tangents[first], normalize_rows(total))
            self.tangents = blender_to_game_array(average.astype(np.float32))

        self.set_weights(mesh_obj, bone_name_to_idx, skin_table)
        self.set_faces(mesh_obj, corner_to_vertex, np.linalg.det(matrix[:3, :3]) < 0)

        self.min = [0.0] * 3
        self.max = [0.0] * 3
        if self.count:
            self.min = self.positions.min(0).tolist()
            self.max = self.positions.max(0).tolist()

    def set_weights(self, mesh_obj, bone_name_to_idx, skin_table):
        self.weights = None
        self.bones = None
        self.skin = 0
        self.skin_bones = []
        group_bones = {group.index: bone_name_to_idx[group.name]
                       for group in mesh_obj.vertex_groups if group.name in bone_name_to_idx}
        if not group_bones:
            return

        vertices = mesh_obj.data.vertices
        weights = [get_vertex_weights(vertices[i], group_bones) for i in self.source_vertices.tolist()]
        # The list of the imported file, and bones that were added since
        skin_bones = [bone_name_to_idx[name] for name in mesh_obj.get("skinned_bones", []) if name in bone_name_to_idx]
        skin_bones += sorted({bone for vertex in weights for bone, _ in vertex}.difference(skin_bones))
        places = {bone: i for i, bone in enumerate(skin_bones)}
        if is_old_import(mesh_obj):
            places = {bone: bone for bone in range(256)}

        self.weights = np.zeros((self.count, 4), dtype=np.uint8)
        self.bones = np.zeros((self.count, 4), dtype=np.uint8)
        self.listed = np.zeros((self.count, 4), dtype=bool)     # also with a weight of 0
        for i, vertex in enumerate(weights):
            for k, (bone, value) in enumerate(vertex or [(skin_bones[0], 255)]):
                self.weights[i, k] = value
                self.bones[i, k] = places[bone]
                self.listed[i, k] = True
        self.skin_bones = skin_bones
        self.skin = skin_table.add(skin_bones, int((self.weights > 0).sum(1).max(initial=1)))

    def set_faces(self, mesh_obj, corner_to_vertex, mirrored):
        """self.faces: (material slot, rows of three vertices), in the order of the slots"""
        mesh = mesh_obj.data
        count = len(mesh.loop_triangles)
        corners = np.empty(count * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get('loops', corners)
        slots = np.empty(count, dtype=np.int32)
        mesh.loop_triangles.foreach_get('material_index', slots)
        triangles = corner_to_vertex[corners].reshape(-1, 3)

        # The front of a face is the other way round in the game
        if mirrored == faces_against_normals(mesh_obj):
            triangles = triangles[:, [0, 2, 1]]
        limit = MAX_FACE_INDICES // 3
        self.faces = []
        for slot in np.unique(slots).tolist():
            group = triangles[slots == slot]
            self.faces += [(slot, group[i:i + limit]) for i in range(0, len(group), limit)]

    def vertex_definition(self, native, offset):
        """The native game has no packed vectors and keeps normals and tangents as floats."""
        vector = MDN_DataType.FLOAT if native else MDN_DataType.FLOAT_COMPRESSED
        pack = unit_normals if native else pack_normals
        elements = [(MDN_Definition.POSITION, MDN_DataType.FLOAT, self.positions)]
        if self.weights is not None:
            elements.append((MDN_Definition.WEIGHT, MDN_DataType.UBYTE, self.weights))
        elements.append((MDN_Definition.NORMAL, vector, pack(self.normals)))
        if self.colors is not None:
            elements.append((MDN_Definition.COLOR, MDN_DataType.UBYTE, self.colors))
        if self.bones is not None:
            elements.append((MDN_Definition.BONEIDX, MDN_DataType.BYTE, self.bones))
        for i, uv in enumerate(self.uvs):
            elements.append((MDN_Definition.TEXTURE00 + i, MDN_DataType.HALFFLOAT, uv))
        if self.tangents is not None:
            elements.append((MDN_Definition.TANGENT, vector, pack(self.tangents)))

        vertex_def = MDN_VertexDefinition(defintionCount=len(elements), stride=12, offset=offset,
                                          definition=[], position=[])
        self.elements = []
        position = 0
        shared = {}
        for i, (component, data_type, values) in enumerate(elements):
            vertex_def.definition[i] = data_type << 4 | component
            # UV sets that are the same are stored once
            key = values.tobytes() if data_type == MDN_DataType.HALFFLOAT else None
            if key is not None and key in shared:
                vertex_def.position[i] = shared[key]
                continue
            vertex_def.position[i] = position
            if key is not None:
                shared[key] = position
            self.elements.append((position, values))
            position += ELEMENT_SIZE[data_type]
        vertex_def.stride = position
        return vertex_def

    def vertex_bytes(self, vertex_def, native):
        if not self.count:
            return b""
        rows = np.zeros((self.count, vertex_def.stride), dtype=np.uint8)
        for position, values in self.elements:
            stored = values.astype(values.dtype.newbyteorder('<' if native else '>'))
            stored = np.frombuffer(stored.tobytes(), np.uint8).reshape(self.count, -1)
            rows[:, position:position + stored.shape[1]] = stored
        return rows.tobytes()

def get_reach(bones):
    """How far from the origin a vertex can get, however the bones turn: the distances from bone to bone
    and then to the farthest corner of the box of the last one."""
    chains = {}
    def chain(index):
        if index not in chains:
            bone = bones[index]
            chains[index] = math.hypot(*bone.parentPos[:3]) + (chain(bone.parent) if bone.parent < len(bones) else 0.0)
        return chains[index]

    return max(chain(i) + math.hypot(*[max(abs(a), abs(b)) for a, b in zip(bone.min[:3], bone.max[:3])])
               for i, bone in enumerate(bones))

def set_bone_bounds(bones, mesh_data):
    """The box around the vertices that a bone moves"""
    boxes = {}
    for data in mesh_data:
        if data.weights is None:
            continue
        for place, bone in enumerate(data.skin_bones):
            moved = ((data.bones == place) & data.listed).any(1)
            if moved.any():
                boxes.setdefault(bone, []).append(data.positions[moved])
    for bone, positions in boxes.items():
        positions = np.concatenate(positions)
        bones[bone].max = positions.max(0).tolist() + [1.0]
        bones[bone].min = positions.min(0).tolist() + [1.0]

def unit_normals(vectors):
    """Vectors from a PS3 model are only about 1 long. The others stay exactly as they are."""
    far = np.abs(np.linalg.norm(vectors, axis=1) - 1) > 1e-5
    return np.where(far[:, None], normalize_rows(vectors), vectors).astype(np.float32)

def natural_order(obj):
    """MDN_Mesh_2 before MDN_Mesh_10"""
    return [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', obj.name)]

def default_mesh_flag(mesh_obj, face_types, has_bones):
    flag = 0 if has_bones else MDN_MeshFlag.STAGE
    if any(face_type & MDN_FaceType.DECAL for face_type in face_types):
        flag |= MDN_MeshFlag.DECAL | MDN_MeshFlag.BLEND | 0x1000
    elif any(face_type & MDN_FaceType.BLEND for face_type in face_types):
        flag |= MDN_MeshFlag.BLEND | 0x1000
    return flag

class ExportMDN(Operator, ExportHelper):
    bl_idname = "export_mesh.mdn"
    bl_label = "Export MDN"
    filename_ext = ".mdn"

    filter_glob: StringProperty(
        default="*.mdn",
        options={'HIDDEN'},
    )

    platform: EnumProperty(
        name="Game",
        items=[
            ('PS3', "PS3", "Big-endian, packed normals"),
            ('NATIVE', "Native (PC)", "Little-endian, normals as floats"),
        ],
        default='PS3',
    )

    texture_set: StringProperty(
        name="Texture Set",
        description="Name or hash of the TXN file that holds the textures. "
                    "Empty: the one of the imported model, or the name of the exported file",
    )

    recalculate_tangents: BoolProperty(
        name="Recalculate Tangents",
        description="Calculate the tangents from the UVs. "
                    "Off: only where the imported model has none. Turn it on after you have changed UVs",
        default=False,
    )

    def get_texture_set(self, meshes, filepath):
        if self.texture_set:
            return strcode_from_name(self.texture_set)
        for mesh_obj in meshes:
            for collection in mesh_obj.users_collection:
                if "mdn_textureSet" in collection:
                    return flag_from_property(collection, "mdn_textureSet", 0)
        return strcode(os.path.splitext(os.path.basename(filepath))[0])

    def write_mdn(self, context, filepath):
        native = self.platform == 'NATIVE'
        writer = BinaryWriter(little_endian=native)
        
        meshes = [obj for obj in bpy.context.selected_objects if obj.type == 'MESH']
        meshes.sort(key=natural_order)
        if not meshes:
            self.report({'ERROR'}, "No meshes selected")
            return {'CANCELLED'}

        armature_obj = None
        for obj in bpy.context.selected_objects:
            if obj.type == 'ARMATURE':
                armature_obj = obj
                break
        if not armature_obj:
            for mesh_obj in meshes:
                if mesh_obj.parent and mesh_obj.parent.type == 'ARMATURE':
                    armature_obj = mesh_obj.parent
                    break
                for modifier in mesh_obj.modifiers:
                    if modifier.type == 'ARMATURE' and modifier.object:
                        armature_obj = modifier.object
                        break
                if armature_obj:
                    break

        bones, bone_name_to_idx = collect_bones(armature_obj) if armature_obj else ([], {})
        groups, mesh_to_group = collect_groups(meshes, armature_obj)
        skin_table = SkinTable()
        mesh_data = [MeshData(mesh_obj, bone_name_to_idx, skin_table, self.recalculate_tangents)
                     for mesh_obj in meshes]
        skins = skin_table.skins
        set_bone_bounds(bones, mesh_data)

        filled = [data for data in mesh_data if data.count]
        bounds_min = [min((data.min[i] for data in filled), default=0.0) for i in range(3)]
        bounds_max = [max((data.max[i] for data in filled), default=0.0) for i in range(3)]
        if bones:
            reach = get_reach(bones)
            bounds_min, bounds_max = [-reach] * 3, [reach] * 3

        material_table = MaterialTable(meshes)
        faces = []
        first_faces = []
        mesh_flags = []
        current_face_offset = 0
        for mesh_obj, data in zip(meshes, mesh_data):
            first_faces.append(len(faces))
            for slot, triangles in data.faces:
                material = mesh_obj.material_slots[slot].material if slot < len(mesh_obj.material_slots) else None
                face_type = flag_from_property(material, "mdn_faceType", MDN_FaceType.TRIANGLES) if material else 0
                first, last = int(triangles.min()), int(triangles.max())
                faces.append(MDN_Face(
                    type=face_type | MDN_FaceType.TRIANGLES,
                    count=triangles.size,
                    offset=current_face_offset,
                    matGroup=material_table.index(material),
                    start=first,
                    size=min(last - first + 1, 0xFFFF)
                ))
                current_face_offset += triangles.size * 2
            default = default_mesh_flag(mesh_obj, [face.type for face in faces[first_faces[-1]:]], bool(bones))
            mesh_flags.append(flag_from_property(mesh_obj, "mdn_meshFlag", default))
        materials = material_table.materials
        textures = material_table.textures

        # Initialize header
        header = MDN_Header()
        header.magic = 0x4D444E20  # 'MDN '
        header.filename = self.get_texture_set(meshes, filepath)
        header.numBones = len(bones)
        header.numGroups = len(groups)
        header.numMesh = len(meshes)
        header.numFace = len(faces)
        header.numVertexDefinition = len(meshes)
        header.min = bounds_min + [1.0]
        header.max = bounds_max + [1.0]
        header_start = writer.get_offset()
        header.write(writer)
        
        # 1. Write bones
        writer.pad_to_alignment(16)
        header.boneOffset = writer.get_offset()
        for bone in bones:
            bone.write(writer)
        
        # 2. Write groups
        writer.pad_to_alignment(16)
        header.groupOffset = writer.get_offset()
        for group in groups:
            group.write(writer)
        
        # 3. Write mesh data
        writer.pad_to_alignment(16)
        header.meshOffset = writer.get_offset()
        for mesh_idx, (mesh_obj, data) in enumerate(zip(meshes, mesh_data)):
            mdn_mesh = MDN_Mesh(
                groupIdx=mesh_to_group.get(mesh_obj, 0),
                flag=mesh_flags[mesh_idx],
                numFaceIdx=len(data.faces),
                faceIdx=first_faces[mesh_idx],
                vertexDefIdx=mesh_idx,
                skinIdx=data.skin,
                numVertex=data.count,
                pad=0,
                max=data.max + [1.0],
                min=data.min + [1.0]
            )
            mdn_mesh.write(writer)
        
        # 4. Write face indices
        writer.pad_to_alignment(16)
        header.faceOffset = writer.get_offset()
        for face in faces:
            face.write(writer)
        
        # 5. Write vertex definitions
        writer.pad_to_alignment(16)
        header.vertexDefinitionOffset = writer.get_offset()
        vertex_defs = []
        vertex_offset = 0
        for data in mesh_data:
            vertex_def = data.vertex_definition(native, vertex_offset)
            vertex_def.write(writer)
            vertex_defs.append(vertex_def)
            vertex_offset = (vertex_offset + data.count * vertex_def.stride + 15) & ~15

        # 6. Write materials and collect textures
        writer.pad_to_alignment(16)
        header.materialOffset = writer.get_offset()
        header.numMaterial = len(materials)
        for material in materials:
            material.write(writer)
        
        # 7. Write textures
        writer.pad_to_alignment(16)
        header.textureOffset = writer.get_offset()
        header.numTexture = len(textures)
        for texture in textures:
            texture.write(writer)
        
        # 8. Write skins
        writer.pad_to_alignment(16)
        header.skinOffset = write_skins(writer, skins)
        header.numSkin = len(skins)
        
        # 9. Write vertex buffer
        writer.pad_to_alignment(16)
        header.vertexBufferOffset = writer.get_offset()
        for data, vertex_def in zip(mesh_data, vertex_defs):
            writer.write_bytes(data.vertex_bytes(vertex_def, native))
            writer.pad_to_alignment(16)
        header.vertexBufferSize = writer.get_offset() - header.vertexBufferOffset
        
        # 10. Write face buffer
        writer.pad_to_alignment(16)
        header.faceBufferOffset = writer.get_offset()

        for data in mesh_data:
            for _, triangles in data.faces:
                writer.write_bytes(triangles.astype('<u2' if native else '>u2').tobytes())

        writer.pad_to_alignment(16)
        header.faceBufferSize = writer.get_offset() - header.faceBufferOffset
        
        # Update header
        header.fileSize = writer.get_offset()
        writer.seek(header_start)
        header.write(writer)
        writer.seek(header.fileSize)
        writer.data[4:8] = header.filename.to_bytes(4, 'big')      # big-endian in both games, like the magic number
        writer.data[0:4] = header.magic.to_bytes(4, 'big')
        
        # Write the file
        with open(filepath, 'wb') as f:
            f.write(writer.data)
        
        return {'FINISHED'}
        
    def execute(self, context):
        try:
            return self.write_mdn(context, self.filepath)
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}

# How the faces of a material are drawn. The panel changes the numbers that the file has for it.

def objects_with(material):
    return [obj for obj in bpy.data.objects if obj.type == 'MESH' and material.name in obj.data.materials]

def set_face_type(material, face_type):
    material["mdn_faceType"] = f"{face_type | MDN_FaceType.TRIANGLES:04X}"
    material.use_backface_culling = not face_type & MDN_FaceType.TWO_SIDED

DRAW_MODES = [
    ('SOLID', "Solid", "", 0),
    ('BLEND', "See-through", "Glass and the like", MDN_FaceType.BLEND),
    ('DECAL', "Decal", "Lies on another surface, without flicker", MDN_FaceType.BLEND | MDN_FaceType.DECAL),
]

def get_draw_mode(material):
    face_type = flag_from_property(material, "mdn_faceType", 0)
    return 2 if face_type & MDN_FaceType.DECAL else 1 if face_type & MDN_FaceType.BLEND else 0

def set_draw_mode(material, mode):
    keep = flag_from_property(material, "mdn_faceType", 0) & ~(MDN_FaceType.BLEND | MDN_FaceType.DECAL)
    set_face_type(material, keep | DRAW_MODES[mode][3])
    for obj in objects_with(material):      # the mesh has to agree with it
        if "mdn_meshFlag" in obj:
            keep = flag_from_property(obj, "mdn_meshFlag", 0) & ~(MDN_MeshFlag.BLEND | MDN_MeshFlag.DECAL | 0x1000)
            face_types = [flag_from_property(m, "mdn_faceType", 0) for m in obj.data.materials if m]
            obj["mdn_meshFlag"] = f"{keep | default_mesh_flag(obj, face_types, True):08X}"

def face_type_switch(bit):
    def get(material):
        return bool(flag_from_property(material, "mdn_faceType", 0) & bit)

    def set(material, value):
        face_type = flag_from_property(material, "mdn_faceType", 0)
        set_face_type(material, face_type | bit if value else face_type & ~bit)

    return dict(get=get, set=set)

def get_decal_layer(obj):
    return (flag_from_property(obj, "mdn_meshFlag", 0) & MDN_MeshFlag.LAYER_MASK) >> MDN_MeshFlag.LAYER_SHIFT

def set_decal_layer(obj, layer):
    face_types = [flag_from_property(m, "mdn_faceType", 0) for m in obj.data.materials if m]
    has_bones = any(modifier.type == 'ARMATURE' for modifier in obj.modifiers)
    flag = flag_from_property(obj, "mdn_meshFlag", default_mesh_flag(obj, face_types, has_bones))
    obj["mdn_meshFlag"] = f"{flag & ~MDN_MeshFlag.LAYER_MASK | layer << MDN_MeshFlag.LAYER_SHIFT:08X}"

class MATERIAL_PT_mdn(Panel):
    bl_label = "MGS4 MDN"
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        return context.material is not None

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        material = context.material
        layout.prop(material, "mdn_draw_mode")
        layout.prop(material, "mdn_two_sided")
        layout.prop(material, "mdn_cutout")
        if context.object and context.object.type == 'MESH' and get_draw_mode(material) == 2:
            layout.prop(context.object, "mdn_decal_layer")

def menu_func_export(self, context):
    self.layout.operator(ExportMDN.bl_idname, text="MGS4 Model (.mdn)")

def register():
    bpy.types.Material.mdn_draw_mode = EnumProperty(
        name="Draw As", items=[(key, name, text, i) for i, (key, name, text, _) in enumerate(DRAW_MODES)],
        get=get_draw_mode, set=set_draw_mode)
    bpy.types.Material.mdn_two_sided = BoolProperty(name="Both Sides", **face_type_switch(MDN_FaceType.TWO_SIDED))
    bpy.types.Material.mdn_cutout = BoolProperty(name="Cut Out by Alpha", **face_type_switch(MDN_FaceType.CUTOUT))
    bpy.types.Object.mdn_decal_layer = IntProperty(
        name="Decal Layer", description="Higher layers lie on lower ones", min=0, max=255,
        get=get_decal_layer, set=set_decal_layer)
    bpy.utils.register_class(MATERIAL_PT_mdn)
    bpy.utils.register_class(ExportMDN)
    bpy.types.TOPBAR_MT_file_export.append(menu_func_export)

def unregister():
    bpy.types.TOPBAR_MT_file_export.remove(menu_func_export)
    bpy.utils.unregister_class(ExportMDN)
    bpy.utils.unregister_class(MATERIAL_PT_mdn)
    del bpy.types.Object.mdn_decal_layer
    del bpy.types.Material.mdn_cutout
    del bpy.types.Material.mdn_two_sided
    del bpy.types.Material.mdn_draw_mode

if __name__ == "__main__":
    register()
