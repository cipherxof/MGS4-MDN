import bpy
import mathutils
import numpy as np
from bpy_extras.io_utils import ImportHelper
from bpy.props import StringProperty, BoolProperty, EnumProperty
from bpy.types import Operator
from mgs4_mdn_shared import *
import os

bl_info = {
    "name": "Metal Gear Solid 4 MDN Import",
    "author": "cipherxof",
    "version": (1, 1, 0),
    "blender": (4, 3, 2),
    "location": "File > Import > MGS4 MDN (.mdn)",
    "description": "Import MGS4 MDN format",
    "category": "Import-Export",
}

def find_texture_file(textures_path, strcode):
    for i in range(4, 9):
        fname = ("{:0" + str(i) + "X}").format(strcode)
        
        tex_path = os.path.join(textures_path, fname + ".dds")
        if os.path.exists(tex_path):
            return tex_path

        tex_path = os.path.join(textures_path, fname.lower() + ".dds")
        if os.path.exists(tex_path):
            return tex_path

    print(f"Warning: could not find texture {strcode:08x}.dds")
    return tex_path

def game_to_blender(position):
    return mathutils.Vector((position[0], 0.0 - position[2], position[1]))

def create_armature(bones, collection, name="MDN_Armature"):
    armature = bpy.data.armatures.new(name)
    armature_obj = bpy.data.objects.new(name, armature)
    collection.objects.link(armature_obj)
   
    bpy.context.view_layer.objects.active = armature_obj
    bpy.ops.object.mode_set(mode='EDIT')
   
    edit_bones = armature.edit_bones
    bone_list = {}
   
    for idx, mdn_bone in enumerate(bones):
        bone_name = f"{mdn_bone.strcode:08X}"
        edit_bone = edit_bones.new(bone_name)
        bone_list[idx] = edit_bone
        edit_bone["bone_table_index"] = idx

        # Parts that come apart are bound at one place and start at another
        local = np.array(mdn_bone.worldPos[:3])
        if mdn_bone.parent < len(bones):
            local -= bones[mdn_bone.parent].worldPos[:3]
        if np.abs(local - mdn_bone.parentPos[:3]).max() > 0.01:
            edit_bone["mdn_localPosition"] = mdn_bone.parentPos[:3]

        pos = game_to_blender(mdn_bone.worldPos)

        edit_bone.head = pos

        if mdn_bone.parent >= 0 and mdn_bone.parent < len(bones):
            parent_pos = game_to_blender(bones[mdn_bone.parent].worldPos)
            if (parent_pos - pos).length < 0.001:
                edit_bone.tail = pos + mathutils.Vector((0, 0, 0.1))
            else:
                edit_bone.tail = parent_pos
        else:
            edit_bone.tail = pos + mathutils.Vector((0, 0, 0.1))

    for idx, mdn_bone in enumerate(bones):
        if mdn_bone.parent >= 0 and mdn_bone.parent < len(bones):
            bone_list[idx].parent = bone_list[mdn_bone.parent]
   
    bpy.ops.object.mode_set(mode='OBJECT')
   
    return armature_obj, armature.bones

def setup_bone_weights(mesh_obj, weights, bone_places, bones, skin_data):
    """weights, bone_places: four bytes for each vertex. A bone place is a position in the skin's list of bones."""
    names = [f"{bones[bone].strcode:08X}" for bone in skin_data.boneId[:skin_data.count] if bone < len(bones)]
    groups = [mesh_obj.vertex_groups.new(name=name) for name in names]
    mesh_obj["skinned_bones"] = names

    for vert_idx, (vertex_weights, places) in enumerate(zip(weights.tolist(), bone_places.tolist())):
        total = sum(vertex_weights)
        # Some name a bone with a weight of 0. Behind the last one there are only zeros.
        listed = max((i + 1 for i in range(4) if vertex_weights[i] or places[i]), default=0)
        for weight, place in zip(vertex_weights[:listed], places[:listed]):
            if place < len(groups):
                groups[place].add([vert_idx], weight / total, 'ADD')

def create_material(material, textures, base_path, index, face_type):
    mat_name = f"{material.strcode:08X}"
    b_material = bpy.data.materials.new(name=mat_name)
    b_material.use_nodes = True
    
    flags = {
        'useUV1': (material.flag >> 16) & 1,
        'noSpec': (material.flag >> 17) & 1,
        'hasEnv': (material.flag >> 20) & 1
    }
    
    b_material["mdn_flag"] = material.flag
    b_material["mdn_strcode"] = material.strcode
    b_material["mdn_colorCount"] = material.colorCount
    b_material["mdn_index"] = index
    b_material["mdn_faceType"] = f"{face_type:04X}"
    
    for field, prop in TEXTURE_SLOTS[:material.textureCount]:
        texture_index = getattr(material, field)
        if texture_index < len(textures):
            b_material[prop] = textures[texture_index].strcode
    
    b_material["mdn_diffuse_color"] = material.diffuse_color
    b_material["mdn_specular_color"] = material.specular_color
    b_material["mdn_unknown_color1"] = material.unknown_color1
    b_material["mdn_unknown_color2"] = material.unknown_color2
    b_material["mdn_unknown_color3"] = material.unknown_color3
    b_material["mdn_unknown_color4"] = material.unknown_color4
    b_material["mdn_unknown_color5"] = material.unknown_color5
    b_material["mdn_unknown_color6"] = material.unknown_color6
    
    nodes = b_material.node_tree.nodes
    links = b_material.node_tree.links
    nodes.clear()
    
    output = nodes.new('ShaderNodeOutputMaterial')
    principled = nodes.new('ShaderNodeBsdfPrincipled')
    
    if flags['noSpec']:
        principled.inputs['Specular IOR Level'].default_value = 0.0
        principled.inputs['Metallic'].default_value = 0.0
        principled.inputs['Roughness'].default_value = 1.0
    else:
        principled.inputs['Specular IOR Level'].default_value = material.specular_color[0]
        principled.inputs['Metallic'].default_value = material.specular_color[1]
        principled.inputs['Roughness'].default_value = material.specular_color[2]
        
    principled.inputs['Base Color'].default_value = material.diffuse_color
    principled.inputs['Alpha'].default_value = material.diffuse_color[3]
    
    links.new(principled.outputs[0], output.inputs[0])
    
    output.location = (300, 300)
    principled.location = (0, 300)
    
    texture_slots = [
        (material.diffuseIndex, "Diffuse", 0, "Base Color"),
        (material.normalIndex, "Normal", 1, "Normal"),
        (material.specularIndex, "Specular", 2, "Specular IOR Level")
    ][:material.textureCount]
    b_material.use_backface_culling = not face_type & MDN_FaceType.TWO_SIDED
    
    for tex_idx, tex_type, y_offset, input_name in texture_slots:
        if tex_idx >= 0 and tex_idx < len(textures):
            texture = textures[tex_idx]
            tex_path = find_texture_file(base_path, texture.strcode)
            
            if tex_path and os.path.exists(tex_path):
                img_name = f"{texture.strcode:08X}"
                if img_name in bpy.data.images:
                    img = bpy.data.images[img_name]
                else:
                    img = bpy.data.images.load(tex_path)
                    img.name = img_name
                
                tex_node = nodes.new('ShaderNodeTexImage')
                tex_node.image = img
                tex_node.location = (-300, 300 - y_offset * 300)
                
                tex_node["mdn_strcode"] = texture.strcode
                tex_node["mdn_flag"] = texture.flag
                tex_node["mdn_scaleU"] = texture.scaleU
                tex_node["mdn_scaleV"] = texture.scaleV
                tex_node["mdn_posU"] = texture.posU
                tex_node["mdn_posV"] = texture.posV
                tex_node["mdn_texture_type"] = tex_type
                
                mapping = nodes.new('ShaderNodeMapping')
                mapping.inputs['Scale'].default_value[0] = texture.scaleU
                mapping.inputs['Scale'].default_value[1] = texture.scaleV
                mapping.inputs['Location'].default_value[0] = texture.posU
                mapping.inputs['Location'].default_value[1] = texture.posV
                mapping.location = (-500, 300 - y_offset * 300)
                
                uv_map = nodes.new('ShaderNodeUVMap')
                uv_map.uv_map = f"UV{y_offset}"
                uv_map.location = (-700, 300 - y_offset * 300)
                
                links.new(uv_map.outputs[0], mapping.inputs[0])
                links.new(mapping.outputs[0], tex_node.inputs[0])
                
                if tex_type == "Diffuse":
                    links.new(tex_node.outputs['Color'], principled.inputs['Base Color'])
                    if tex_node.image.channels == 4:
                        links.new(tex_node.outputs['Alpha'], principled.inputs['Alpha'])
                        b_material.blend_method = 'HASHED'
                elif tex_type == "Normal" and not flags['noSpec']:
                    normal_map = nodes.new('ShaderNodeNormalMap')
                    normal_map.location = (-100, 0)
                    links.new(tex_node.outputs['Color'], normal_map.inputs['Color'])
                    links.new(normal_map.outputs['Normal'], principled.inputs['Normal'])
                    normal_map.inputs['Strength'].default_value = 0.7
                elif tex_type == "Specular" and not flags['noSpec']:
                    links.new(tex_node.outputs['Color'], principled.inputs['Specular IOR Level'])
    
    return b_material

def read_triangles(data, little_endian, start, face, num_vertices):
    """Rows of three vertex numbers, turned so that the front is where Blender expects it."""
    indices = np.frombuffer(data, '<u2' if little_endian else '>u2', face.count, start).astype(np.int32)

    if face.type & MDN_FaceType.TRIANGLES:
        triangles = indices[:len(indices) // 3 * 3].reshape(-1, 3)
    else:
        strips = []
        for strip in np.split(indices, np.flatnonzero(indices == 0xFFFF)):
            strip = strip[strip != 0xFFFF]
            for i in range(len(strip) - 2):
                strips.append(strip[[i, i + 1, i + 2]] if i % 2 == 0 else strip[[i + 1, i, i + 2]])
        triangles = np.array(strips, dtype=np.int32).reshape(-1, 3)

    a, b, c = triangles.T
    usable = (a != b) & (b != c) & (a != c) & (triangles.max(axis=1, initial=0) < num_vertices)
    if not usable.all():
        print(f"Warning: left out {np.count_nonzero(~usable)} triangles without an area")
    return triangles[usable][:, [0, 2, 1]]

def set_vertex_vectors(mesh, name, vectors):
    attribute = mesh.attributes.new(name, 'FLOAT_VECTOR', 'POINT')
    attribute.data.foreach_set('vector', game_to_blender_array(vectors).ravel())

def fill_mesh(mesh, elements, triangles, slots):
    """triangles: rows of vertex numbers, slots: the material slot of each"""
    mesh.from_pydata(game_to_blender_array(elements[MDN_Definition.POSITION]).tolist(), [], triangles.tolist())
    mesh.polygons.foreach_set('material_index', slots)
    mesh.polygons.foreach_set('use_smooth', np.ones(len(triangles), dtype=bool))
    corners = triangles.ravel()

    normals = elements.get(MDN_Definition.NORMAL)
    if normals is not None:
        if bpy.app.version >= (4, 5, 0):
            set_vertex_vectors(mesh, "custom_normal", normals)     # kept exactly
        else:
            mesh.normals_split_custom_set_from_vertices(game_to_blender_array(normals).tolist())

    tangents = elements.get(MDN_Definition.TANGENT)
    if tangents is not None:
        set_vertex_vectors(mesh, "mdn_tangent", tangents)

    for i in range(6):
        uvs = elements.get(MDN_Definition.TEXTURE00 + i)
        if uvs is None and i == 0:
            uvs = elements.get(MDN_Definition.TEXTURE3DS)
        if uvs is not None:
            uv_layer = mesh.uv_layers.new(name=f"UV{i}")
            uv_layer.data.foreach_set('uv', (uvs * np.array([1, -1], dtype=np.float32))[corners].ravel())

    colors = elements.get(MDN_Definition.COLOR)
    if colors is not None:
        color_layer = mesh.color_attributes.new("Col", 'BYTE_COLOR', 'CORNER')
        color_layer.data.foreach_set('color_srgb', (colors[corners] / 255.0).astype(np.float32).ravel())

    mesh.update()

class ImportMDN(Operator, ImportHelper):
    bl_idname = "import_mesh.mdn"
    bl_label = "Import MDN"
    filename_ext = ".mdn"

    filter_glob: StringProperty(
        default="*.mdn",
        options={'HIDDEN'},
    )

    def read_mdn_data(self, context, filepath):
        print(f"\nImporting MDN: {filepath}")
        base_path = os.path.dirname(filepath)
        
        with open(filepath, 'rb') as file:
            data = file.read()
        
        little_endian = is_little_endian(data)
        reader = BinaryReader(data, little_endian)
        header = MDN_Header.read(reader)
        if little_endian:       # these two are big-endian in both games
            header.filename = int.from_bytes(data[4:8], 'big')
        
        # Read all data structures first
        reader.seek(header.boneOffset)
        bones = [MDN_Bone.read(reader) for _ in range(header.numBones)]
        
        reader.seek(header.skinOffset)
        skins = [MDN_Skin.read(reader) for _ in range(header.numSkin)] if header.numSkin > 0 else []
        
        reader.seek(header.materialOffset)
        materials = [MDN_Material.read(reader) for _ in range(header.numMaterial)]
        
        reader.seek(header.textureOffset)
        textures = [MDN_Texture.read(reader) for _ in range(header.numTexture)]
        
        reader.seek(header.groupOffset)
        groups = [MDN_Group.read(reader) for _ in range(header.numGroups)]
        
        reader.seek(header.meshOffset)
        meshes = [MDN_Mesh.read(reader) for _ in range(header.numMesh)]
        
        reader.seek(header.vertexDefinitionOffset)
        vertex_defs = [MDN_VertexDefinition.read(reader) for _ in range(header.numVertexDefinition)]
        
        reader.seek(header.faceOffset)
        faces = [MDN_Face.read(reader) for _ in range(header.numFace)]
        
        # Everything of this file goes into a collection, which also keeps what belongs to the whole model
        collection = bpy.data.collections.new(os.path.splitext(os.path.basename(filepath))[0])
        collection["mdn_textureSet"] = f"{header.filename:06X}"
        context.scene.collection.children.link(collection)

        # Create armature first if we have bones
        armature_obj = None
        if bones:
            armature_obj, bone_data = create_armature(bones, collection)
            
        # A material that the file draws in several ways becomes one Blender material for each way
        b_materials = {}
        def get_material(face):
            key = (face.matGroup, face.type)
            if key not in b_materials:
                b_materials[key] = create_material(materials[face.matGroup], textures, base_path + "/textures", *key)
            return b_materials[key]
        
        # Create parent groups first
        group_objects = {}
        for idx, group in enumerate(groups):
            group_name = f"MeshGroup_{group.strcode:08X}"
            empty_obj = bpy.data.objects.new(group_name, None)
            empty_obj.empty_display_type = 'CUBE'
            empty_obj["mdn_index"] = idx
            empty_obj["mdn_groupFlag"] = f"{group.flag:X}"
            collection.objects.link(empty_obj)
            group_objects[idx] = empty_obj
        
        # Set up group hierarchy
        for idx, group in enumerate(groups):
            if group.parent >= 0 and group.parent < len(groups):
                group_objects[idx].parent = group_objects[group.parent]
        
        # Create meshes and assign to groups
        mesh_objects = {}
        for mesh_idx, mdn_mesh in enumerate(meshes):
            # Verify indices
            if mdn_mesh.vertexDefIdx >= len(vertex_defs) or mdn_mesh.faceIdx >= len(faces):
                print(f"Invalid indices for mesh {mesh_idx}")
                continue
                
            mesh_name = f"MDN_Mesh_{mesh_idx}"
            mesh_data = bpy.data.meshes.new(name=mesh_name)
            mesh_obj = bpy.data.objects.new(mesh_name, mesh_data)
            mesh_obj["mdn_meshFlag"] = f"{mdn_mesh.flag:08X}"
            collection.objects.link(mesh_obj)
            
            vertex_def = vertex_defs[mdn_mesh.vertexDefIdx]
            elements = read_vertex_elements(
                data, little_endian, header.vertexBufferOffset + vertex_def.offset, vertex_def, mdn_mesh.numVertex)
            mesh_obj["mdn_tangents"] = MDN_Definition.TANGENT in elements
            
            # Each group of faces gets a material slot. Large groups are split in the file, they continue in the next one.
            triangles = []
            slots = []
            previous = None
            for face in faces[mdn_mesh.faceIdx:mdn_mesh.faceIdx + mdn_mesh.numFaceIdx]:
                if previous != (face.matGroup, face.type):
                    mesh_data.materials.append(get_material(face) if face.matGroup < len(materials) else None)
                    previous = (face.matGroup, face.type)
                triangles.append(read_triangles(
                    data, little_endian, header.faceBufferOffset + face.offset, face, mdn_mesh.numVertex))
                slots += [len(mesh_data.materials) - 1] * len(triangles[-1])
            
            if triangles and MDN_Definition.POSITION in elements:
                fill_mesh(mesh_data, elements, np.concatenate(triangles), slots)
            
            # Parent to appropriate group
            if mdn_mesh.groupIdx < len(groups):
                mesh_obj.parent = group_objects[mdn_mesh.groupIdx]
            
            weights = elements.get(MDN_Definition.WEIGHT)
            bone_places = elements.get(MDN_Definition.BONEIDX)
            if armature_obj and weights is not None and bone_places is not None and mdn_mesh.skinIdx < len(skins):
                setup_bone_weights(mesh_obj, weights, bone_places, bones, skins[mdn_mesh.skinIdx])
                modifier = mesh_obj.modifiers.new(name="Armature", type='ARMATURE')
                modifier.object = armature_obj
            
            mesh_objects[mesh_idx] = mesh_obj
        
        return {'FINISHED'}


    def execute(self, context):
        return self.read_mdn_data(context, self.filepath)

def menu_func_import(self, context):
    self.layout.operator(ImportMDN.bl_idname, text="MGS4 Model (.mdn)")

def register():
    bpy.utils.register_class(ImportMDN)
    bpy.types.TOPBAR_MT_file_import.append(menu_func_import)

def unregister():
    bpy.utils.unregister_class(ImportMDN)
    bpy.types.TOPBAR_MT_file_import.remove(menu_func_import)

if __name__ == "__main__":
    register()