#!/usr/bin/env python3
"""Генератор крошечной тестовой сцены (куб + сфера + плоскость, вращающийся куб).

  blender --background --python blender_scripts/make_test_scene.py -- --output scenes/test.blend [--frames 24]

Нужен для проверки пайплайна без собственной сцены (в workflow: scene_file = "demo").
"""

import argparse
import math
import sys

import bpy  # type: ignore


def parse_args():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    p.add_argument("--frames", type=int, default=24)
    return p.parse_args(argv)


def material(name, rgba):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    mat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = rgba
    return mat


def main():
    args = parse_args()
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene

    bpy.ops.mesh.primitive_plane_add(size=10, location=(0, 0, 0))
    bpy.context.object.data.materials.append(material("floor", (0.8, 0.8, 0.8, 1)))

    bpy.ops.mesh.primitive_cube_add(size=1.4, location=(-1, 0, 0.7))
    cube = bpy.context.object
    cube.data.materials.append(material("cube", (0.9, 0.2, 0.1, 1)))
    cube.rotation_euler = (0, 0, 0)
    cube.keyframe_insert("rotation_euler", frame=1)
    cube.rotation_euler = (0, 0, math.radians(360))
    cube.keyframe_insert("rotation_euler", frame=max(2, args.frames))

    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.8, location=(1.2, 0.3, 0.8))
    bpy.context.object.data.materials.append(material("sphere", (0.1, 0.4, 0.9, 1)))

    bpy.ops.object.light_add(type="SUN", location=(4, -4, 6))
    bpy.context.object.data.energy = 4
    bpy.context.object.rotation_euler = (math.radians(50), 0, math.radians(30))

    bpy.ops.object.camera_add(location=(0, -6, 3.2), rotation=(math.radians(65), 0, 0))
    scene.camera = bpy.context.object

    scene.frame_start, scene.frame_end = 1, max(2, args.frames)
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 8
    scene.render.resolution_x = scene.render.resolution_y = 256
    scene.world = bpy.data.worlds.new("world")
    bpy.ops.wm.save_as_mainfile(filepath=args.output)
    print(f"Test scene saved: {args.output}")


if __name__ == "__main__":
    main()
