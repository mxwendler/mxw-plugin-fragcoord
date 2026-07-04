"""
MXWendler media plugin: render a FragCoord.xyz shader as generative media.

Address a clip's media as any of:
    fragcoord://https://fragcoord.xyz/s/iys9as8a
    fragcoord://iys9as8a

The plugin fetches the shader passes from fragcoord.xyz (background thread),
wraps them in a GLSL 3.30 harness that provides the FragCoord built-in
uniforms (u_resolution, u_time, u_mouse, ...), and renders directly into the
media's stream texture via onRenderFrameGL - no readback, no upload (same
pattern as plugin_opengl_cube_direct / plugin_shadertoy).

FragCoord's shader model (reverse-engineered from the site's runtime):
  - a shader is a list of passes: 'common' (shared code, prepended to every
    pass), 'main' (the visible image), plus optional auxiliary buffer passes
  - user code is a COMPLETE fragment stage: it defines void main() and writes
    'fragColor'; the site injects "#version 300 es", precision statements,
    "out vec4 fragColor;" and the built-in uniform declarations, stripping
    duplicate declarations that also appear in user code (older shaders
    declare u_resolution/u_time themselves)
  - u_main samples the main pass's PREVIOUS frame (feedback); auxiliary
    passes are sampled via u_pass1..N / u_<passname>

Multipass: auxiliary passes ARE rendered here, each into its own ping-pong
texture pair (so self-feedback works), aux passes first in their sort order,
main last - main therefore samples this frame's aux output. Per-pass
resolution presets, filter, wrap and float buffer formats are honored.

Fetching, two attempts:
  1. the official Developer API  https://fragcoord.xyz/api/v1/shaders/<slug>
     (+ /source) when a key is available (env FRAGCOORD_API_KEY, or a one-line
     api_key.txt next to this file). Keys are Pro-only, created under
     Settings -> Developer API, and look like "fc_live_...".
  2. keyless: the site's Supabase backend with the same publishable key the
     website itself ships to every browser (public by design). Reads the
     'shaders' / 'shader_passes' / 'profiles' tables; refuses source-hidden
     marketplace shaders, exactly like the site.

The fetched source is cached in the project file through onSave()/onLoad():
a saved show replays offline, without fragcoord.xyz. Use the "Reload" button
in the clip panel to re-fetch.

Sketch limitations:
  - u_audio / u_keyboard / u_webcam are bound to a 1x1 black dummy
  - tuner / custom texture uniforms (u_param, u_tex, ...) stay at zero/black
  - no 3D buffers, no multiple render targets, no mipmapped pass textures
  - GLSL ES 3.00 source is compiled as GLSL 3.30 core; legacy "100" shaders
    get the site's own light conversion (gl_FragColor -> fragColor, ...)
  - language must be 'glsl' (no wgsl)

Install once with:
    pip install moderngl numpy
"""

import os
import re
import json
import time
import datetime
import threading
import urllib.parse
import urllib.request

import moderngl

import mxw_imgui  # host UI: draw controls in the clip panel (onRenderPanel)


# ----------------------------------------------------------------------------------
# fragcoord.xyz fetching (no GL, safe on a background thread)

API_BASE = "https://fragcoord.xyz/api/v1"

# the site's own public ("publishable") backend key, shipped to every browser
# by fragcoord.xyz itself - it only grants what anonymous site visitors get
SUPABASE_URL = "https://ixyhaetjrmcgekzydqit.supabase.co"
SUPABASE_KEY = "sb_publishable_VTjbNt5YVkFRu7HGxzR0fA_6ZmWiLLD"

PASS_FIELDS = ("pass_type,name,code,sort_order,language,resolution_preset,"
               "custom_resolution,texture_filter,texture_wrap,buffer_format,repeat_count")


def _slug_from_uri(uri):
    # accept "fragcoord://<full url>" as well as "fragcoord://<bare slug>";
    # shader pages are https://fragcoord.xyz/s/<slug>
    s = str(uri or "")
    if "://" in s:
        s = s.split("://", 1)[1]          # strip our scheme, keeps an inner http(s)://
    m = re.search(r"fragcoord\.xyz/(?:s|snippet)/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    s = s.strip().strip("/")
    if re.fullmatch(r"[A-Za-z0-9_-]{4,32}", s):
        return s
    return None


def _api_key():
    key = os.environ.get("FRAGCOORD_API_KEY", "").strip()
    if key:
        return key
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_key.txt")
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _http_json(url, headers):
    req = urllib.request.Request(url, headers=dict(
        {"User-Agent": "MXWendler fragcoord media plugin"}, **headers))
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def _normalize_passes(raw_passes):
    # -> ordered pass dicts (code + the render settings we honor)
    passes = []
    for p in raw_passes or []:
        if (p.get("language") or "glsl") != "glsl":
            raise RuntimeError("pass '%s' is not GLSL" % p.get("name"))
        passes.append({
            "pass_type": (p.get("pass_type") or p.get("type") or "").lower(),
            "name": p.get("name") or "",
            "code": p.get("code") or "",
            "sort_order": p.get("sort_order") or 0,
            "resolution_preset": p.get("resolution_preset") or "full",
            "custom_resolution": p.get("custom_resolution"),
            "texture_filter": p.get("texture_filter"),
            "texture_wrap": p.get("texture_wrap"),
            "buffer_format": p.get("buffer_format"),
            "repeat_count": p.get("repeat_count") or 1,
        })
    passes.sort(key=lambda p: p["sort_order"])
    if not any(p["pass_type"] == "main" for p in passes):
        raise RuntimeError("shader has no main pass")
    return passes


def _fetch_via_api(slug, key):
    # official developer api (Pro): metadata + pass source. response envelope
    # is {"data": ...}; parsed defensively since the exact shape is undocumented
    h = {"Authorization": "Bearer " + key}
    meta = _http_json(API_BASE + "/shaders/" + urllib.parse.quote(slug), h)
    meta = meta.get("data", meta) if isinstance(meta, dict) else {}
    src = _http_json(API_BASE + "/shaders/" + urllib.parse.quote(slug) + "/source", h)
    src = src.get("data", src) if isinstance(src, dict) else src
    raw = src.get("passes", src) if isinstance(src, dict) else src
    author = meta.get("author") or {}
    return {
        "title": meta.get("title") or slug,
        "author": (author.get("username") if isinstance(author, dict) else author) or "?",
        "glsl_version": meta.get("glsl_version") or "300es",
        "passes": _normalize_passes(raw),
    }


def _fetch_via_supabase(slug):
    # keyless fallback: the site's own backend, same access as any browser
    h = {"apikey": SUPABASE_KEY, "Authorization": "Bearer " + SUPABASE_KEY}
    rows = _http_json(
        SUPABASE_URL + "/rest/v1/shaders?slug=eq." + urllib.parse.quote(slug)
        + "&select=id,title,user_id,glsl_version,visibility,source_hidden", h)
    if not rows:
        raise RuntimeError("shader '%s' not found (private?)" % slug)
    sh = rows[0]
    if sh.get("source_hidden"):
        raise RuntimeError("source is hidden for this shader (marketplace)")
    raw = _http_json(
        SUPABASE_URL + "/rest/v1/shader_passes?shader_id=eq." + sh["id"]
        + "&select=" + PASS_FIELDS + "&order=sort_order.asc", h)
    author = "?"
    try:
        prof = _http_json(
            SUPABASE_URL + "/rest/v1/profiles?id=eq." + sh["user_id"]
            + "&select=username", h)
        if prof:
            author = prof[0].get("username") or "?"
    except Exception:
        pass
    return {
        "title": sh.get("title") or slug,
        "author": author,
        "glsl_version": sh.get("glsl_version") or "300es",
        "passes": _normalize_passes(raw),
    }


def _fetch_shader(slug):
    errors = []
    key = _api_key()
    if key:
        try:
            return _fetch_via_api(slug, key)
        except Exception as e:
            errors.append("api: " + str(e))
    try:
        return _fetch_via_supabase(slug)
    except Exception as e:
        errors.append("site: " + str(e))
    raise RuntimeError("; ".join(errors) or "fetch failed")


# ----------------------------------------------------------------------------------
# GL harness

VERTEX_SHADER = """
#version 330
// fullscreen triangle from gl_VertexID, no vertex buffer needed
void main() {
    vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2));
    gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
}
"""

# fragcoord's built-in uniforms (site prelude); user re-declarations are stripped
BUILTIN_UNIFORMS = [
    ("vec2", "u_resolution"), ("float", "u_time"), ("float", "u_time_delta"),
    ("int", "u_frame"), ("vec4", "u_mouse"), ("vec2", "u_drag"),
    ("float", "u_scroll"), ("vec4", "u_date"), ("float", "u_refresh_rate"),
    ("int", "u_recursion"), ("int", "u_max_recursion"), ("int", "u_color_gamut"),
    ("vec3", "u_camera_pos"), ("vec3", "u_camera_dir"),
    ("sampler2D", "u_main"), ("sampler2D", "u_audio"),
    ("sampler2D", "u_keyboard"), ("sampler2D", "u_webcam"),
]

# the passes render into OUR ping-pong textures; this blit copies the main
# pass into MXW's stream texture, forcing the alpha opaque. NO y-flip: the
# host expects standard GL bottom-up content in plugin media textures (see
# plugin_web_media, which flipud's its top-down screenshots for the same
# reason), and a fragcoord pass already renders exactly that
COPY_FRAGMENT_SHADER = """
#version 330
uniform sampler2D u_source;
uniform vec2 u_size;
out vec4 f_col;
void main() {
    vec2 uv = gl_FragCoord.xy / u_size;
    f_col = vec4(texture(u_source, uv).rgb, 1.0);
}
"""

_VERSION_RE = re.compile(r"^[ \t]*#version[^\n]*\n?", re.M)
_PRECISION_RE = re.compile(r"^[ \t]*precision\s+\w+\s+\w+\s*;[^\n]*\n?", re.M)
_OUT_RE = re.compile(r"^[ \t]*(layout\s*\([^)]*\)\s*)?out\s+vec4\s+\w+\s*;[^\n]*\n?", re.M)

# buffer_format -> (components, moderngl dtype); rgba8 is the site default
_BUFFER_FORMATS = {"rgba8": "f1", "rgba16f": "f2", "rgba32f": "f4"}


def _sanitize_pass_uniform(name, index):
    # sampler name for an auxiliary pass, like the site: "Buffer A" -> u_buffer_a
    n = re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]+", "_", str(name).strip().lower())).strip("_")
    if not n:
        return "u_pass%d" % index
    if n[0].isdigit():
        n = "p" + n
    return ("u_" + n)[:64]


def _build_pass_sources(passes, glsl_version):
    """
    -> (renderables, all_sampler_names)
    renderables: one dict per rendered pass, aux passes first (their sort
    order), main last: {"kind","name","source","sampler_names","settings"}.
    every pass gets: prelude + all common passes + its own code.
    """
    commons = [p["code"] for p in passes if p["pass_type"] == "common"]
    aux = [p for p in passes if p["pass_type"] not in ("common", "main")]
    main = [p for p in passes if p["pass_type"] == "main"]

    # sampler uniform names, per aux pass both the index-based and the
    # name-based variant (user code may reference either)
    all_names, per_pass_names = [], []
    for i, p in enumerate(aux):
        names = ["u_pass%d" % (i + 1)]
        named = _sanitize_pass_uniform(p["name"], i + 1)
        if named not in names:
            names.append(named)
        per_pass_names.append(names)
        all_names += names

    prelude = "#version 330\nout vec4 fragColor;\n"
    prelude += "".join("uniform %s %s;\n" % (t, n) for t, n in BUILTIN_UNIFORMS)
    prelude += "".join("uniform sampler2D %s;\n" % n for n in all_names)
    prelude += "#line 1\n"

    def build_user_code(code):
        user = "\n".join(commons + [code])
        if glsl_version == "100":
            # the site's own light legacy conversion (webgl1 -> webgl2 style)
            user = re.sub(r"\btexture2D\s*\(", "texture(", user)
            user = re.sub(r"\btextureCube\s*\(", "texture(", user)
            user = re.sub(r"\bgl_FragColor\b", "fragColor", user)
        # strip what the harness provides (the site does the same on its prelude)
        user = _VERSION_RE.sub("", user)
        user = _PRECISION_RE.sub("", user)
        user = _OUT_RE.sub("", user)
        for _, name in BUILTIN_UNIFORMS:
            user = re.sub(r"^[ \t]*uniform\s+\w+\s+" + name + r"\s*;[^\n]*\n?", "", user, flags=re.M)
        for name in all_names:
            user = re.sub(r"^[ \t]*uniform\s+sampler2D\s+" + name + r"\s*;[^\n]*\n?", "", user, flags=re.M)
        return user

    renderables = []
    for i, p in enumerate(aux):
        renderables.append({
            "kind": "aux", "name": p["name"] or ("pass%d" % (i + 1)),
            "source": prelude + build_user_code(p["code"]),
            "sampler_names": per_pass_names[i], "settings": p})
    renderables.append({
        "kind": "main", "name": "main",
        "source": prelude + build_user_code(main[0]["code"]),
        "sampler_names": [], "settings": main[0]})
    return renderables, all_names


def _set_uniform(prog, name, value):
    # unused uniforms are optimized away by the GLSL compiler - ignore those
    try:
        prog[name].value = value
    except Exception:
        pass


def _pass_target_size(settings, media_w, media_h):
    preset = (settings.get("resolution_preset") or "full").lower()
    if preset in ("half", "quarter", "eighth"):
        s = {"half": 2, "quarter": 4, "eighth": 8}[preset]
        return (max(1, media_w // s), max(1, media_h // s))
    cr = settings.get("custom_resolution")
    if isinstance(cr, dict) and cr.get("width") and cr.get("height"):
        return (int(cr["width"]), int(cr["height"]))
    if isinstance(cr, (list, tuple)) and len(cr) == 2 and cr[0] and cr[1]:
        return (int(cr[0]), int(cr[1]))
    return (media_w, media_h)


# ----------------------------------------------------------------------------------
class gl_pass:
    # one rendered pass: program + ping-pong pair (write target / previous
    # frame). 'published' is what other passes sample: last frame's texture
    # until the pass rendered this frame, then the fresh one.
    def __init__(self, ctx, renderable):
        self.kind = renderable["kind"]
        self.name = renderable["name"]
        self.sampler_names = renderable["sampler_names"]
        self.settings = renderable["settings"]
        self.prog = ctx.program(
            vertex_shader=VERTEX_SHADER, fragment_shader=renderable["source"])
        self.vao = ctx.vertex_array(self.prog, [])
        self.tex = None
        self.fbo = None
        self.write_index = 0
        self.published = None
        self.size = (0, 0)
        self.size_key = None

    def ensure_targets(self, ctx, media_w, media_h):
        size = _pass_target_size(self.settings, media_w, media_h)
        if self.size_key == size:
            return
        if self.fbo:
            for f in self.fbo:
                f.release()
            for t in self.tex:
                t.release()
        dtype = _BUFFER_FORMATS.get(
            (self.settings.get("buffer_format") or "rgba8").lower(), "f1")
        filt = (self.settings.get("texture_filter") or "linear").lower()
        wrap = (self.settings.get("texture_wrap") or "clamp").lower()
        self.tex = []
        for _ in range(2):
            t = ctx.texture(size, 4, dtype=dtype)
            t.filter = (moderngl.NEAREST, moderngl.NEAREST) if filt == "nearest" \
                else (moderngl.LINEAR, moderngl.LINEAR)
            t.repeat_x = t.repeat_y = wrap in ("repeat", "mirror")
            self.tex.append(t)
        self.fbo = [ctx.framebuffer(color_attachments=[t]) for t in self.tex]
        for f in self.fbo:
            f.use()
            ctx.clear(0.0, 0.0, 0.0, 0.0)
        self.write_index = 0
        self.published = self.tex[1]
        self.size = size
        self.size_key = size

    def previous(self):
        return self.tex[1 - self.write_index]

    def finish_frame(self):
        self.published = self.tex[self.write_index]
        self.write_index = 1 - self.write_index

    def release(self):
        if self.fbo:
            for f in self.fbo:
                f.release()
            for t in self.tex:
                t.release()
        self.fbo = self.tex = None
        if self.vao:
            self.vao = None
        if self.prog:
            self.prog.release()
            self.prog = None


# ----------------------------------------------------------------------------------
class fragcoord_instance:
    def __init__(self):
        self.width = 1280
        self.height = 720
        self.fps = 60.0

        # what the user typed / what is loaded (uri_text drives the panel field)
        self.uri_text = ""
        self.title = ""
        self.author = ""
        self.glsl_version = "300es"
        self.passes = []

        # fetch worker -> render thread handshake. 'pending' carries a freshly
        # fetched shader dict; compiled on the render thread, where the GL
        # context is current. status/errors are shown in the clip panel.
        self.lock = threading.Lock()
        self.pending = None
        self.status = ""

        # u_time is integrated (dt * media_speed) so the clip playback speed
        # scales and reverses shader time; media_speed set via onSetSpeed()
        self.shader_time = 0.0
        self.last_time = time.monotonic()
        self.media_speed = 1.0
        self.frame_index = 0
        self.mouse = (0.5, 0.5)  # normalized panel sliders -> u_mouse

        # GL objects, built lazily on the render thread
        self.ctx = None
        self.gl_passes = None        # [gl_pass], aux first, main last
        self.copy_prog = None
        self.copy_vao = None
        self.dummy = None            # 1x1 black: u_audio/u_keyboard/u_webcam
        self.out_fbo = None
        self.out_key = None          # (texture, w, h) the output fbo wraps


storage = {}


def _start_fetch(inst, uri_or_slug):
    slug = _slug_from_uri(uri_or_slug)
    if not slug:
        with inst.lock:
            inst.status = "not a fragcoord.xyz url / slug: " + str(uri_or_slug)
        return
    with inst.lock:
        inst.status = "fetching " + slug + " .."

    def worker():
        try:
            shader = _fetch_shader(slug)
            with inst.lock:
                inst.pending = shader
                inst.status = "'%s' by %s" % (shader["title"], shader["author"])
        except Exception as e:
            with inst.lock:
                inst.status = "fetch failed: " + str(e)

    threading.Thread(target=worker, daemon=True).start()


def _compile_pending(inst):
    # swap in freshly arrived shader source; on error keep the previous passes
    # running and report in the panel. must run with MXW's GL context current.
    with inst.lock:
        pending = inst.pending
        inst.pending = None
    if pending is None:
        return
    current = None
    try:
        renderables, _ = _build_pass_sources(pending["passes"], pending["glsl_version"])
        fresh = []
        for r in renderables:
            current = r["name"]
            fresh.append(gl_pass(inst.ctx, r))
        if inst.gl_passes:
            for p in inst.gl_passes:
                p.release()
        inst.gl_passes = fresh
        inst.title = pending["title"]
        inst.author = pending["author"]
        inst.glsl_version = pending["glsl_version"]
        inst.passes = pending["passes"]
        inst.shader_time = 0.0
        inst.frame_index = 0
    except Exception as e:
        with inst.lock:
            inst.status = "GLSL compile failed (pass '%s'): %s" % (current, e)


def _apply_frame_uniforms(inst, prog, pass_size, dt):
    d = datetime.datetime.now()
    _set_uniform(prog, "u_resolution", (float(pass_size[0]), float(pass_size[1])))
    _set_uniform(prog, "u_time", inst.shader_time)
    _set_uniform(prog, "u_time_delta", dt * inst.media_speed)
    _set_uniform(prog, "u_frame", inst.frame_index)
    # xy: cursor pos in pixels, zw: click pos (negative when not pressed)
    _set_uniform(prog, "u_mouse",
                 (inst.mouse[0] * pass_size[0], inst.mouse[1] * pass_size[1], -1.0, -1.0))
    _set_uniform(prog, "u_drag", (0.0, 0.0))
    _set_uniform(prog, "u_scroll", 0.0)
    _set_uniform(prog, "u_date",
                 (float(d.year), float(d.month), float(d.day),
                  d.hour * 3600.0 + d.minute * 60.0 + d.second))
    _set_uniform(prog, "u_refresh_rate", inst.fps)
    _set_uniform(prog, "u_recursion", 0)
    _set_uniform(prog, "u_max_recursion", 1)
    _set_uniform(prog, "u_color_gamut", 0)
    _set_uniform(prog, "u_camera_pos", (0.0, 0.0, 0.0))
    _set_uniform(prog, "u_camera_dir", (0.0, 0.0, -1.0))


# ----------------------------------------------------------------------------------
def onOpen(uri):
    # no GL here: defer to the first onRenderFrameGL, where MXWendler guarantees
    # its own GL context is current. the fetch runs on a background thread, so
    # opening never blocks on the network.
    inst = fragcoord_instance()
    storage[media_id] = inst
    inst.uri_text = str(uri)
    _start_fetch(inst, uri)

    # width, height, length(frames), fps, has_alpha
    return (inst.width, inst.height, 1, inst.fps, True)


def onRenderFrameGL(frame, texture, width, height):
    inst = storage.get(media_id)
    if inst is None:
        return False

    if inst.ctx is None:
        # attach to MXWendler's context (never a standalone one)
        inst.ctx = moderngl.create_context()
        inst.dummy = inst.ctx.texture((1, 1), 4, b"\x00\x00\x00\xff")
        inst.copy_prog = inst.ctx.program(
            vertex_shader=VERTEX_SHADER, fragment_shader=COPY_FRAGMENT_SHADER)
        inst.copy_vao = inst.ctx.vertex_array(inst.copy_prog, [])

    inst.width, inst.height = int(width), int(height)
    _compile_pending(inst)

    # the fbo wrapping MXW's stream texture. only OUR fbo is released - the
    # external texture belongs to MXWendler and the handle can change (the
    # host recreates the stream texture on a render size change)
    if inst.out_key != (int(texture), inst.width, inst.height):
        if inst.out_fbo is not None:
            inst.out_fbo.release()
        color = inst.ctx.external_texture(int(texture), (inst.width, inst.height), 4, 0, "f1")
        inst.out_fbo = inst.ctx.framebuffer(color_attachments=[color])
        inst.out_key = (int(texture), inst.width, inst.height)

    if not inst.gl_passes:
        # nothing fetched/compiled yet: hold black, the frame is still ours
        inst.out_fbo.use()
        inst.ctx.clear(0.0, 0.0, 0.0, 1.0)
        return True

    # integrate shader time scaled by clip playback speed: 0 freezes, negative
    # runs backwards. clamp dt so a paused/blocked host cannot jump.
    now = time.monotonic()
    dt = min(now - inst.last_time, 0.1)
    inst.last_time = now
    inst.shader_time += dt * inst.media_speed
    inst.frame_index += 1

    for p in inst.gl_passes:
        p.ensure_targets(inst.ctx, inst.width, inst.height)
    main_pass = inst.gl_passes[-1]

    # render aux passes (their sort order) then main. each pass samples:
    #   unit 0: main's previous frame (u_main feedback)
    #   unit 1: black dummy (u_audio / u_keyboard / u_webcam)
    #   unit 2+i: aux pass i - fresh this frame once rendered, else last frame
    for p in inst.gl_passes:
        _apply_frame_uniforms(inst, p.prog, p.size, dt)
        main_pass.previous().use(location=0)
        _set_uniform(p.prog, "u_main", 0)
        inst.dummy.use(location=1)
        for name in ("u_audio", "u_keyboard", "u_webcam"):
            _set_uniform(p.prog, name, 1)
        for i, ap in enumerate(inst.gl_passes[:-1]):
            unit = 2 + i
            ap.published.use(location=unit)
            for name in ap.sampler_names:
                _set_uniform(p.prog, name, unit)
        p.fbo[p.write_index].use()
        p.vao.render(moderngl.TRIANGLES, vertices=3)
        p.finish_frame()

    # copy the main pass into MXW's stream texture (alpha forced opaque; no
    # y-flip, plugin media textures are standard GL bottom-up - see the
    # COPY_FRAGMENT_SHADER remark)
    inst.out_fbo.use()
    main_pass.published.use(location=0)
    _set_uniform(inst.copy_prog, "u_source", 0)
    _set_uniform(inst.copy_prog, "u_size", (float(inst.width), float(inst.height)))
    inst.copy_vao.render(moderngl.TRIANGLES, vertices=3)

    # the host snapshots and restores all GL state around this call
    return True


def onRenderPanel():
    # clip panel controls. the host sets the module global 'media_id' before the
    # call; mxw is mid-frame with an active imgui context here.
    inst = storage.get(media_id)
    if inst is None:
        return
    mxw_imgui.set_next_item_width(300)
    changed, value = mxw_imgui.input_text("FragCoord URL / slug", inst.uri_text, 512)
    if changed:
        inst.uri_text = value
    mxw_imgui.same_line()
    if mxw_imgui.button("Reload"):
        _start_fetch(inst, inst.uri_text)

    with inst.lock:
        status = inst.status
    if status:
        mxw_imgui.text_wrapped(status)

    # u_mouse without a mouse: two sliders (0..1 of the surface)
    mxw_imgui.set_next_item_width(300)
    changed_x, mx = mxw_imgui.slider_float("Mouse X", inst.mouse[0], 0.0, 1.0)
    mxw_imgui.set_next_item_width(300)
    changed_y, my = mxw_imgui.slider_float("Mouse Y", inst.mouse[1], 0.0, 1.0)
    if changed_x or changed_y:
        inst.mouse = (mx, my)

    if mxw_imgui.button("Restart Time"):
        inst.shader_time = 0.0
        inst.frame_index = 0


def onSpeedRange():
    # clip playback speed scales u_time: 0 freezes the shader, negative reverses
    return (-10.0, 10.0)


def onSetSpeed(speed):
    inst = storage.get(media_id)
    if inst is None:
        return
    inst.media_speed = float(speed)


def onSizeChange(w, h):
    # the host recreates the stream texture; the next onRenderFrameGL sees new
    # keys and rebuilds the output fbo + per-pass targets. just record it.
    inst = storage.get(media_id)
    if inst is None:
        return
    inst.width, inst.height = int(w), int(h)


def onDisplayName():
    inst = storage.get(media_id)
    if inst is None or not inst.title:
        return None
    return "fragcoord: '%s' by %s" % (inst.title, inst.author)


def onSave():
    # cache the fetched passes in the project file: a saved show replays offline
    inst = storage.get(media_id)
    if inst is None or not inst.passes:
        return None
    try:
        return json.dumps({
            "uri": inst.uri_text, "title": inst.title, "author": inst.author,
            "glsl_version": inst.glsl_version, "passes": inst.passes})
    except Exception:
        return None


def onLoad(state):
    # called once after onOpen() on project load. seed the cached passes as
    # pending immediately, so the shader runs without network; the fetch started
    # by onOpen() re-compiles the same (or a freshly edited) source when it lands.
    inst = storage.get(media_id)
    if inst is None or not state:
        return
    try:
        d = json.loads(state)
        if d.get("passes"):
            with inst.lock:
                inst.uri_text = d.get("uri", inst.uri_text)
                inst.pending = {
                    "title": d.get("title", ""),
                    "author": d.get("author", "?"),
                    "glsl_version": d.get("glsl_version", "300es"),
                    "passes": _normalize_passes(d["passes"]),
                }
                if not inst.status:
                    inst.status = "restored from project cache"
    except Exception:
        pass


def onClose():
    inst = storage.pop(media_id, None)
    if inst is None:
        return
    # release only OUR wrappers; the external stream texture and the context
    # belong to MXWendler
    if inst.gl_passes:
        for p in inst.gl_passes:
            p.release()
    inst.gl_passes = None
    inst.out_fbo = None
    inst.copy_vao = None
    inst.copy_prog = None
    inst.dummy = None
    inst.ctx = None
