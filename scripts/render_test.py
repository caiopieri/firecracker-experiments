import bpy
import os

out_dir = "/mnt/user"
os.makedirs(out_dir, exist_ok=True)

bpy.ops.wm.read_factory_settings(use_empty=True)

# Camera
cam_data = bpy.data.cameras.new("Camera")
cam_obj = bpy.data.objects.new("Camera", cam_data)
bpy.context.scene.collection.objects.link(cam_obj)
cam_obj.location = (4.0, -4.0, 3.0)
cam_obj.rotation_euler = (1.1, 0.0, 0.785)
bpy.context.scene.camera = cam_obj

# Light
light_data = bpy.data.lights.new(name="Sun", type="SUN")
light_data.energy = 3.0
light_obj = bpy.data.objects.new(name="Sun", object_data=light_data)
bpy.context.scene.collection.objects.link(light_obj)
light_obj.location = (5.0, -5.0, 10.0)

# Mesh (subdivided cube to exercise CPU briefly)
bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0.0, 0.0, 0.0))
cube = bpy.context.active_object
mod = cube.modifiers.new(name="Subsurf", type="SUBSURF")
mod.levels = 3
mod.render_levels = 3

scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 8
scene.render.resolution_x = 320
scene.render.resolution_y = 240
scene.render.filepath = os.path.join(out_dir, "render.png")

blend_path = os.path.join(out_dir, "project.blend")
bpy.ops.wm.save_as_mainfile(filepath=blend_path)
bpy.ops.render.render(write_still=True)

print(f"BLENDER_OK blend={blend_path} size={os.path.getsize(blend_path)}")
