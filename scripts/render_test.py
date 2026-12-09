import bpy
import os
import sys

out_dir = "/mnt/user"
os.makedirs(out_dir, exist_ok=True)
blend_path = os.path.join(out_dir, "cena.blend")


def create_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)

    cam_data = bpy.data.cameras.new("Camera")
    cam_obj = bpy.data.objects.new("Camera", cam_data)
    bpy.context.scene.collection.objects.link(cam_obj)
    cam_obj.location = (4.0, -4.0, 3.0)
    cam_obj.rotation_euler = (1.1, 0.0, 0.785)
    bpy.context.scene.camera = cam_obj

    light_data = bpy.data.lights.new(name="Sun", type="SUN")
    light_data.energy = 3.5
    light_obj = bpy.data.objects.new(name="Sun", object_data=light_data)
    bpy.context.scene.collection.objects.link(light_obj)
    light_obj.location = (5.0, -5.0, 10.0)

    bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0.0, 0.0, 0.0))
    cube = bpy.context.active_object
    mod = cube.modifiers.new(name="Subsurf", type="SUBSURF")
    mod.levels = 3
    mod.render_levels = 3

    bpy.ops.mesh.primitive_uv_sphere_add(radius=1.0, location=(2.2, 0.0, 0.5))

    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.use_denoising = False
    scene.cycles.samples = 16
    scene.render.resolution_x = 640
    scene.render.resolution_y = 480

    bpy.ops.wm.save_as_mainfile(filepath=blend_path)
    print(f"SCENE_CREATED {blend_path}")


def render_to(out_name):
    bpy.ops.wm.open_mainfile(filepath=blend_path)
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.use_denoising = False
    scene.cycles.samples = 16
    scene.render.resolution_x = 640
    scene.render.resolution_y = 480
    out_path = os.path.join(out_dir, out_name)
    scene.render.filepath = out_path
    bpy.ops.render.render(write_still=True)
    print(f"RENDER_OK {out_path} size={os.path.getsize(out_path)}")


if __name__ == "__main__":
    argv = sys.argv
    args = argv[argv.index("--") + 1:] if "--" in argv else []
    mode = args[0] if args else "1core"
    if not os.path.exists(blend_path) or mode == "create":
        create_scene()
    if mode == "1core":
        render_to("render_1core.png")
    elif mode == "burst":
        render_to("render_burst.png")
