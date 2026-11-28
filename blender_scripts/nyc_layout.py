"""Blender layout for the NYC run (5 shots x 4 s). Builds a blocky NYC street set, mannequins, dogs,
fence, truck and Manhattan-Bridge towers, animates the action and renders per shot:
  <out>/<shot>/depth_####.png   (mist/depth control video for the AI stage, near = white)
  <out>/<shot>/prev_####.png    (workbench preview, for checking the blocking)
Usage: blender -b -P nyc_layout.py -- --out DIR [--shots s1,s2] [--fps 16] [--frames 65]
"""
import bpy, math, sys, os, random
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
def arg(name, default):
    return argv[argv.index(name) + 1] if name in argv else default
OUT = arg("--out", "//nyc_layout")
SHOTS = arg("--shots", "s1,s2,s3,s4,s5").split(",")
FPS = int(arg("--fps", "16"))
NF = int(arg("--frames", "65"))
W, H = 832, 480
random.seed(7)

def clear():
    bpy.ops.wm.read_factory_settings(use_empty=True)

def box(name, loc, size, rot=(0, 0, 0), parent=None):
    bpy.ops.mesh.primitive_cube_add(size=1, location=loc, rotation=rot)
    o = bpy.context.object; o.name = name; o.scale = size
    if parent: o.parent = parent
    return o

def cyl(name, loc, r, d, rot=(0, 0, 0), parent=None):
    bpy.ops.mesh.primitive_cylinder_add(radius=r, depth=d, location=loc, rotation=rot, vertices=12)
    o = bpy.context.object; o.name = name
    if parent: o.parent = parent
    return o

def sph(name, loc, r, parent=None):
    bpy.ops.mesh.primitive_uv_sphere_add(radius=r, location=loc, segments=16, ring_count=8)
    o = bpy.context.object; o.name = name
    if parent: o.parent = parent
    return o

def empty(name, loc=(0, 0, 0), parent=None):
    o = bpy.data.objects.new(name, None); bpy.context.collection.objects.link(o)
    o.location = loc
    if parent: o.parent = parent
    return o

def key(o, f, loc=None, rot=None):
    if loc is not None: o.location = loc; o.keyframe_insert("location", frame=f)
    if rot is not None: o.rotation_euler = rot; o.keyframe_insert("rotation_euler", frame=f)

# ---------- set pieces ----------
def street(length=160, width=12, y0=-20):
    box("road", (0, y0 + length / 2, -0.05), (width, length, 0.1))
    for s in (-1, 1):
        box(f"walk{s}", (s * (width / 2 + 2), y0 + length / 2, 0.08), (4, length, 0.16))
        y = y0
        while y < y0 + length:
            h = random.uniform(10, 30); d = random.uniform(8, 16)
            b = box(f"bld{s}_{int(y)}", (s * (width / 2 + 4 + 5), y + d / 2, h / 2), (10, d, h))
            for k in range(3):  # fire-escape slabs
                box(f"fe{s}_{int(y)}_{k}", (s * (width / 2 + 4 - 0.6), y + d / 2, 3 + k * 3), (1.2, 3, 0.1))
            y += d + 0.5
        for y in range(int(y0), int(y0 + length), 15):  # lamp posts
            cyl(f"lamp{s}_{y}", (s * (width / 2 + 0.6), y, 2.5), 0.08, 5)

def cab(name, loc, yaw=0):
    p = empty(name, loc); p.rotation_euler = (0, 0, yaw)
    box(name + "_body", (0, 0, 0.6), (1.9, 4.6, 0.8), parent=p)
    box(name + "_top", (0, -0.2, 1.25), (1.7, 2.2, 0.55), parent=p)
    box(name + "_sign", (0, -0.2, 1.62), (0.6, 0.25, 0.2), parent=p)
    return p

def fence(x=0.0, y0=-6, y1=6, h=2.3):
    for y in range(int(y0), int(y1) + 1, 2):
        cyl(f"post{y}", (x, y, h / 2), 0.04, h)
    box("rail", (x, (y0 + y1) / 2, h), (0.06, y1 - y0, 0.06))
    # chain-link: thin mesh panel with holes faked by a wire grid
    for z in [0.2 + i * 0.25 for i in range(9)]:
        box(f"wire_h{z:.2f}", (x, (y0 + y1) / 2, z), (0.015, y1 - y0, 0.015))
    for y in [y0 + i * 0.25 for i in range(int((y1 - y0) / 0.25) + 1)]:
        box(f"wire_v{y:.2f}", (x, y, h / 2), (0.015, 0.015, h))

def bridge(y=140):
    for x in (-14, 14):
        for dx in (-3, 3):
            box(f"tower{x}{dx}", (x + dx, y, 35), (2.5, 4, 70))
        box(f"arch{x}", (x, y, 62), (9, 4, 4))
    box("deck", (0, y, 18), (60, 10, 2.5))
    for k in range(-10, 11):
        cyl(f"cable{k}", (k * 2.8, y, 40), 0.15, 44, rot=(0, math.radians(k * 2), 0))
    for i in range(14):  # skyline behind
        box(f"sky{i}", (-70 + i * 10, y + 60 + random.uniform(0, 30), 0), (8, 8, random.uniform(60, 180)))

def truck(name, loc):
    p = empty(name, loc)
    box(name + "_cab", (0, -4.2, 1.9), (2.5, 2.6, 3.0), parent=p)
    box(name + "_hood", (0, -5.9, 1.4), (2.4, 1.0, 1.6), parent=p)
    box(name + "_trailer", (0, 3.6, 2.2), (2.6, 12.5, 3.6), parent=p)
    for yy in (-5.2, -2.5, 6, 8.5):
        for xx in (-1.2, 1.2):
            cyl(f"{name}_w{yy}{xx}", (xx, yy, 0.55), 0.55, 0.4, rot=(0, math.radians(90), 0), parent=p)
    return p

# ---------- mannequin ----------
class Person:
    def __init__(self, name, loc=(0, 0, 0), yaw=0.0, scale=1.0, hood=False):
        self.root = empty(name, loc); self.root.rotation_euler = (0, 0, yaw); self.root.scale = (scale,) * 3
        r = self.root
        self.hips = empty(name + "_hips", (0, 0, 1.0), r)
        self.torso = empty(name + "_torso", (0, 0, 0.0), self.hips)
        box(name + "_chest", (0, 0, 0.32), (0.38, 0.22, 0.6), parent=self.torso)
        self.head = sph(name + "_head", (0, 0, 0.78), 0.12, parent=self.torso)
        if hood: sph(name + "_hood", (0, 0.02, 0.8), 0.15, parent=self.torso)
        self.limbs = {}
        for side, sx in (("L", 1), ("R", -1)):
            sh = empty(f"{name}_sh{side}", (sx * 0.24, 0, 0.58), self.torso)
            cyl(f"{name}_ua{side}", (0, 0, -0.16), 0.045, 0.32, parent=sh)
            el = empty(f"{name}_el{side}", (0, 0, -0.32), sh)
            cyl(f"{name}_fa{side}", (0, 0, -0.14), 0.04, 0.28, parent=el)
            hand = empty(f"{name}_hand{side}", (0, 0, -0.3), el)
            hp = empty(f"{name}_hp{side}", (sx * 0.1, 0, -0.02), self.hips)
            cyl(f"{name}_th{side}", (0, 0, -0.22), 0.07, 0.44, parent=hp)
            kn = empty(f"{name}_kn{side}", (0, 0, -0.45), hp)
            cyl(f"{name}_sn{side}", (0, 0, -0.22), 0.055, 0.44, parent=kn)
            box(f"{name}_ft{side}", (0, -0.06, -0.47), (0.1, 0.24, 0.08), parent=kn)
            self.limbs[side] = dict(sh=sh, el=el, hand=hand, hp=hp, kn=kn)

    def pose(self, f, run_phase=None, run_amp=1.0, arm=None, lean=0.0, crouch=0.0):
        """run_phase in radians drives a run cycle; arm overrides right arm (sh_x, sh_z, el_x)."""
        for side, sgn in (("L", 1), ("R", -1)):
            L = self.limbs[side]
            ph = (run_phase or 0) * sgn
            a = math.sin(ph) * 0.9 * run_amp if run_phase is not None else 0
            key(L["hp"], f, rot=(a - crouch * 1.2, 0, 0))
            key(L["kn"], f, rot=(max(0, -math.sin(ph + 0.6)) * 1.3 * run_amp + crouch * 2.0, 0, 0))
            if side == "R" and arm is not None:
                key(L["sh"], f, rot=(arm[0], 0, arm[1])); key(L["el"], f, rot=(arm[2], 0, 0))
            else:
                key(L["sh"], f, rot=(-a * 0.9, 0, 0)); key(L["el"], f, rot=(-0.9 if run_phase is not None else -0.2, 0, 0))
        key(self.torso, f, rot=(lean, 0, 0))
        key(self.hips, f, loc=(0, 0, 1.0 - crouch * 0.45 + (abs(math.sin(run_phase or 0)) * 0.05 if run_phase is not None else 0)))

class Dog:
    def __init__(self, name, loc, yaw=0.0, scale=1.35):
        self.root = empty(name, loc); self.root.rotation_euler = (0, 0, yaw); self.root.scale = (scale,) * 3
        r = self.root
        self.body = empty(name + "_body", (0, 0, 0.55), r)
        box(name + "_torso", (0, 0, 0), (0.34, 0.85, 0.36), parent=self.body)
        self.head = empty(name + "_neck", (0, -0.45, 0.12), self.body)
        box(name + "_skull", (0, -0.15, 0.08), (0.26, 0.3, 0.24), parent=self.head)
        self.jaw = empty(name + "_jawp", (0, -0.22, 0.0), self.head)
        box(name + "_jaw", (0, -0.12, -0.02), (0.18, 0.22, 0.07), parent=self.jaw)
        self.legs = []
        for i, (x, y) in enumerate([(0.12, -0.32), (-0.12, -0.32), (0.12, 0.32), (-0.12, 0.32)]):
            lp = empty(f"{name}_leg{i}", (x, y, -0.12), self.body)
            cyl(f"{name}_legm{i}", (0, 0, -0.2), 0.045, 0.42, parent=lp)
            self.legs.append(lp)
        cyl(name + "_tail", (0, 0.5, 0.12), 0.025, 0.3, rot=(math.radians(-40), 0, 0), parent=self.body)

    def pose(self, f, phase, amp=1.0, bite=0.0, rear=0.0):
        for i, lp in enumerate(self.legs):
            key(lp, f, rot=(math.sin(phase + (0 if i in (0, 3) else math.pi)) * 0.7 * amp, 0, 0))
        key(self.body, f, loc=(0, 0, 0.55 + abs(math.sin(phase)) * 0.08 * amp + rear * 0.3), rot=(rear * -0.6, 0, 0))
        key(self.jaw, f, rot=(bite * 0.7, 0, 0))

# ---------- camera / render ----------
def camera(loc, look, lens=28):
    bpy.ops.object.camera_add(location=loc)
    c = bpy.context.object; c.data.lens = lens; c.data.clip_end = 400
    tgt = empty("cam_target", look)
    con = c.constraints.new("TRACK_TO"); con.target = tgt; con.track_axis = "TRACK_NEGATIVE_Z"; con.up_axis = "UP_Y"
    bpy.context.scene.camera = c
    return c, tgt

def setup_render(shot, mist_far):
    sc = bpy.context.scene
    sc.render.resolution_x, sc.render.resolution_y = W, H
    sc.render.fps = FPS; sc.frame_start = 0; sc.frame_end = NF - 1
    if not sc.world: sc.world = bpy.data.worlds.new("w")
    sc.world.mist_settings.start = 0.5; sc.world.mist_settings.depth = mist_far; sc.world.mist_settings.falloff = "INVERSE_QUADRATIC"
    sc.render.engine = "CYCLES"; sc.cycles.samples = 4; sc.cycles.device = "CPU"; sc.cycles.use_denoising = False
    vl = sc.view_layers[0]; vl.use_pass_mist = True
    sc.use_nodes = True
    nt = sc.node_tree; nt.nodes.clear()
    rl = nt.nodes.new("CompositorNodeRLayers")
    inv = nt.nodes.new("CompositorNodeInvert")
    comp = nt.nodes.new("CompositorNodeComposite")
    nt.links.new(rl.outputs["Mist"], inv.inputs["Color"]); nt.links.new(inv.outputs["Color"], comp.inputs["Image"])
    sc.render.image_settings.file_format = "PNG"; sc.render.image_settings.color_mode = "BW"
    sc.render.filepath = os.path.join(OUT, shot, "depth_")
    sc.view_settings.view_transform = "Standard"

def shake(cam_tgt, amp, f):
    return (random.uniform(-amp, amp), random.uniform(-amp, amp), random.uniform(-amp, amp))

# ---------- shots ----------
def shot_s1():
    street(length=60, width=6, y0=-5)
    cab("cab", (1.2, 40, 0), yaw=math.radians(90))
    DY = 7.0
    d1 = Dog("dogA", (-0.5, DY, 0), yaw=math.radians(90)); d2 = Dog("dogB", (0.5, DY, 0), yaw=math.radians(-90))
    c, t = camera((0, 0, 1.65), (0, DY, 0.7), lens=26)
    for f in range(NF):
        tt = f / (NF - 1)
        cy = 0 + 1.8 * min(tt, 0.5)
        key(c, f, loc=(math.sin(f * 0.9) * 0.05, cy, 1.65 + abs(math.sin(f * 0.9)) * 0.06))
        key(t, f, loc=(math.sin(f * 0.45) * 0.15, DY, 0.7))
        if f < 30:  # fight: circling, rearing, biting each other
            ang = f * 0.35
            for d, s in ((d1, 1), (d2, -1)):
                p = (s * 0.6 * math.cos(ang), DY + s * 0.4 * math.sin(ang), 0)
                key(d.root, f, loc=p, rot=(0, 0, math.atan2(-(p[1] - DY), -p[0]) - math.pi / 2))
                d.pose(f, phase=f * 0.9, amp=0.6, bite=abs(math.sin(f * 0.8)), rear=max(0, math.sin(f * 0.4 + (0 if s > 0 else 1.5))))
        else:  # both turn and charge the camera
            k = (f - 30) / (NF - 31)
            for d, x0 in ((d1, -0.5), (d2, 0.5)):
                y = DY - (DY - (cy + 0.9)) * (k ** 1.3)
                key(d.root, f, loc=(x0 * (1 - k) + (0.2 if x0 > 0 else -0.25) * k, y, 0.25 * math.sin(k * math.pi) if k > 0.8 else 0),
                    rot=(0, 0, math.radians(180)))
                d.pose(f, phase=f * 1.6, amp=1.2, bite=0.8, rear=0.6 if k > 0.85 else 0)
    return 35

def shot_s2():
    street(length=60, width=10, y0=-25)
    fence(x=0.0, y0=-5, y1=5)
    cab("cab", (6, 14, 0), yaw=math.radians(90))
    p = Person("hero", (-5, 0, 0), yaw=math.radians(-90))
    c, t = camera((5.5, -1.8, 0.9), (0, 0, 1.6), lens=24)
    for f in range(NF):
        tt = f / (NF - 1)
        key(c, f, loc=(5.5 - 0.8 * tt, -1.8 - 0.4 * tt, 0.9))
        key(t, f, loc=(-0.5 + 2.5 * tt, 0.2 * tt, 1.5))
        if f <= 14:  # run-up
            x = -5 + 4.2 * (f / 14); z = 0; pitch = 0; ph = f * 0.9
            p.pose(f, run_phase=ph, lean=0.25)
        elif f <= 34:  # vault arc over the fence (rail at 2.3 m)
            k = (f - 14) / 20
            x = -0.8 + 2.0 * k; z = 1.75 * math.sin(k * math.pi); pitch = -1.2 * math.sin(k * math.pi)
            p.pose(f, run_phase=None, crouch=0.6 * math.sin(k * math.pi), arm=(-2.6, 0, -0.2), lean=0.6)
        elif f <= 40:  # landing on the far side
            k = (f - 34) / 6
            x = 1.2 + 0.6 * k; z = 0; pitch = 0
            p.pose(f, crouch=0.7 * (1 - k) + 0.2, lean=0.4)
        else:  # keeps running away from the fence
            k = (f - 40) / (NF - 41)
            x = 1.8 + 4.0 * k; z = 0; pitch = 0
            p.pose(f, run_phase=f * 0.9, lean=0.25)
        key(p.root, f, loc=(x, 0, z), rot=(0, pitch, math.radians(-90)))
    return 30

def shot_s3():
    # underpass: tunnel box
    box("tun_floor", (0, 10, -0.05), (5, 40, 0.1)); box("tun_ceil", (0, 10, 3.3), (5, 40, 0.1))
    box("tun_wl", (-2.5, 10, 1.6), (0.1, 40, 3.3)); box("tun_wr", (2.5, 10, 1.6), (0.1, 40, 3.3))
    for y in range(-5, 30, 4): box(f"lamp{y}", (0, y, 3.2), (0.2, 1.2, 0.08))
    hero = Person("hero", (0.4, 3.6, 0), yaw=math.radians(180))
    att = Person("att", (-0.3, 5.4, 0), yaw=math.radians(0), hood=True)
    knife = box("knife", (0, 0, -0.12), (0.03, 0.03, 0.28), parent=att.limbs["R"]["hand"])
    c, t = camera((2.3, 4.3, 1.55), (-0.6, 4.6, 1.3), lens=18)
    for f in range(NF):
        tt = f / (NF - 1)
        # attacker steps forward with walking legs, slashes wide arcs right->left->right
        ay = 5.4 - 1.4 * min(1, tt * 1.3)
        swing = math.sin(f * 0.42)
        att.pose(f, run_phase=f * 0.55, run_amp=0.5, arm=(-1.4 - 0.4 * abs(swing), 1.6 * swing, -0.3), lean=-0.25)
        key(att.root, f, loc=(-0.3 + 0.2 * swing, ay, 0), rot=(0, 0, math.radians(180) + 0.35 * swing))
        # heroine: duck on swing 1, sidestep on swing 2, then pushes past
        duck = max(0, math.sin(f * 0.42 - 0.3)) if f < 30 else 0
        side = 0.0 if f < 26 else min(1.0, (f - 26) / 8) * 0.8
        if f >= 44:
            k = (f - 44) / (NF - 45); hy = 3.6 + 3.4 * k; side = 0.8 - 0.6 * k
            hero.pose(f, run_phase=f * 0.9, lean=0.3)
            key(hero.root, f, loc=(0.4 - side, hy, 0), rot=(0, 0, math.radians(180)))
        else:
            hero.pose(f, crouch=0.55 * duck, lean=-0.35 * (1 - duck) + 0.5 * duck)
            key(hero.root, f, loc=(0.4 - side, 3.6 - 0.25 * duck, 0), rot=(0, 0, math.radians(180) - side * 0.5))
        sx, sy, sz = shake(t, 0.06, f)
        key(c, f, loc=(2.3 + sx, 4.3 + 0.6 * tt + sy, 1.55 + sz))
    return 14

def shot_s4():
    street(length=80, width=12, y0=-20)
    box("bank", (0, 14, 6), (18, 6, 12))
    for x in range(-8, 9, 3): cyl(f"col{x}", (x, 10.6, 3.5), 0.45, 7)
    box("steps", (0, 10.2, 0.25), (16, 1.6, 0.5))
    cab("cab1", (-4.5, -2, 0), yaw=0); cab("cab2", (4.5, 22, 0), yaw=0)
    robbers = []
    for i, x in enumerate((-3.5, 0.0, 3.5)):
        r = Person(f"rob{i}", (x, 9.0, 0), yaw=math.radians(180 + (i - 1) * 12))
        box(f"rifle{i}", (0, -0.35, -0.05), (0.06, 0.8, 0.1), parent=r.limbs["R"]["hand"])
        robbers.append(r)
    shards = [box(f"glass{i}", (random.uniform(-7, 7), 11.0, random.uniform(2, 6)), (0.15, 0.02, 0.2)) for i in range(40)]
    peds = [Person(f"ped{i}", (random.uniform(-8, 8), random.uniform(3, 7), 0), yaw=random.uniform(0, 6.28), scale=0.97) for i in range(5)]
    hero = Person("hero", (-7, 1.2, 0), yaw=math.radians(90))
    c, t = camera((-2.0, -1.5, 1.5), (0, 6, 2.0), lens=24)
    for f in range(NF):
        tt = f / (NF - 1)
        for i, r in enumerate(robbers):
            recoil = 0.12 * (1 if (f + i * 2) % 4 < 2 else 0)
            r.pose(f, run_phase=f * 0.6 if f > 40 else None, run_amp=0.6, arm=(-1.5 + recoil, 0.1, -0.4 - recoil), lean=-0.1)
            key(r.root, f, loc=((-3.5, 0.0, 3.5)[i] + (0.06 * (f - 40) if f > 40 else 0), 9.0 - (0.08 * (f - 40) if f > 40 else 0), 0))
        for j, s in enumerate(shards):
            fs = 8 + (j % 10)
            if f >= fs:
                k = (f - fs) / FPS
                key(s, f, loc=(s.location.x if f == fs else s.location.x, 11.0 - 6.0 * k, max(0.02, s.location.z - 4.9 * k * k + 1.0 * k)),
                    rot=(f * 0.4 + j, f * 0.3, 0))
            else:
                key(s, f, loc=s.location, rot=(0, 0, 0))
        for i, pd in enumerate(peds):
            pd.pose(f, run_phase=f * 0.9 + i, lean=0.3)
            pd.root.keyframe_insert("location", frame=0)
            key(pd.root, f, loc=pd.root.location + Vector((math.cos(pd.root.rotation_euler.z) * 0.12, math.sin(pd.root.rotation_euler.z) * 0.12, 0)))
        hero.pose(f, run_phase=f * 1.0, lean=0.35)
        key(hero.root, f, loc=(-6 + 11 * tt, 1.2, 0))
        key(t, f, loc=(-5 + 10 * tt, 6, 1.8))
        key(c, f, loc=(-2.0 + 3.0 * tt, -1.5, 1.5))
    return 40

def shot_s5():
    street(length=170, width=12, y0=-10)
    bridge(y=150)
    tr = truck("truck", (0.8, 70, 0))
    cab("cab", (-4.5, 25, 0)); cab("cab2", (4.5, 45, 0))
    hero = Person("hero", (0.5, 3.6, 0), yaw=math.radians(180))
    c, t = camera((0.6, -3.0, 0.9), (0.5, 30, 6.0), lens=22)
    for f in range(NF):
        tt = f / (NF - 1)
        ty = 70 - 66 * min(1, tt ** 1.15)
        key(tr, f, loc=(0.8, ty, 0.03 * math.sin(f * 1.7)))
        if f < 30:  # she runs toward camera in the truck's lane, looks back
            hero.pose(f, run_phase=f * 1.0, lean=0.3)
            key(hero.root, f, loc=(0.5, 3.6 - 0.03 * f, 0), rot=(0, 0, math.radians(180)))
        elif f < 44:  # dive sideways out of the path
            k = (f - 30) / 14
            hero.pose(f, crouch=0.3, arm=(-2.8, -0.4, 0), lean=0.4)
            key(hero.root, f, loc=(0.5 - 3.6 * k, 2.7 - 0.2 * k, 0.9 * math.sin(k * math.pi)), rot=(0, -1.4 * math.sin(k * math.pi * 0.5), math.radians(180) - 1.2 * k))
        else:  # roll on the pavement as the truck roars past
            k = (f - 44) / (NF - 45)
            hero.pose(f, crouch=0.6, lean=0.6)
            key(hero.root, f, loc=(-3.1 - 0.8 * k, 2.5, 0.05), rot=(k * 6.28, -1.4, math.radians(180) - 1.2))
        sx, sy, sz = shake(t, 0.04, f)
        key(c, f, loc=(0.6 + sx, -3.0 + sy, 0.9 + sz))
    return 230

SHOT_FN = dict(s1=shot_s1, s2=shot_s2, s3=shot_s3, s4=shot_s4, s5=shot_s5)

for sid in SHOTS:
    clear()
    far = SHOT_FN[sid]()
    setup_render(sid, far)
    os.makedirs(os.path.join(OUT, sid), exist_ok=True)
    bpy.ops.render.render(animation=True)
    # workbench preview for checking the blocking
    sc = bpy.context.scene
    sc.use_nodes = False
    sc.render.engine = "BLENDER_WORKBENCH"; sc.display.shading.light = "STUDIO"; sc.display.shading.color_type = "RANDOM"
    sc.render.image_settings.color_mode = "RGB"
    sc.render.filepath = os.path.join(OUT, sid, "prev_")
    bpy.ops.render.render(animation=True)
    print(f"[layout] {sid} done", flush=True)
