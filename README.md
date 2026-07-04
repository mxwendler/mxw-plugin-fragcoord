# plugin_fragcoord

MXWendler media plugin (sketch): renders a [FragCoord.xyz](https://fragcoord.xyz)
shader as generative media, directly into the media stream texture
(`onRenderFrameGL`, no readback).

## Use

Create a clip with media address:

    fragcoord://https://fragcoord.xyz/s/iys9as8a
    fragcoord://iys9as8a

or use the plugin's *Create* button and paste another URL into the clip panel
field, then *Reload*.

## How it works

1. The shader slug is parsed from the URL (`fragcoord.xyz/s/<slug>`).
2. Passes are fetched on a background thread:
   the official Developer API when a key is present (`FRAGCOORD_API_KEY` env
   var or `api_key.txt` next to this file; keys are Pro-only, "fc_live_..."),
   otherwise keyless through the site's public Supabase backend - the same
   publishable key fragcoord.xyz ships to every browser. Source-hidden
   marketplace shaders are refused, like on the site.
3. Common + Main passes are wrapped in a GLSL 3.30 harness that provides the
   FragCoord built-in uniforms (`u_resolution`, `u_time`, `u_mouse`, `u_main`,
   ...); duplicate declarations in user code are stripped, matching the
   site's own runtime. FragCoord shaders define `void main()` and write
   `fragColor` directly.
4. Every pass renders into an own ping-pong texture pair - so `u_main` /
   self feedback works - auxiliary passes first, main last; a final blit
   copies the main pass into MXWendler's stream texture (alpha forced
   opaque, no y-flip: plugin media textures are standard GL bottom-up).
5. The fetched source is cached in the project file (`onSave`/`onLoad`):
   saved shows replay **offline**.

Clip playback speed scales `u_time` (0 freezes, negative reverses). The clip
panel provides Mouse X/Y sliders (`u_mouse`), a status line with fetch- and
GLSL-compile errors, and a time restart.

## Limitations

- auxiliary passes are rendered (with resolution preset, filter, wrap and
  float buffer format honored), but `u_audio` / `u_keyboard` / `u_webcam`
  are bound to a 1x1 black dummy
- no 3D buffers, multiple render targets, mipmapped pass textures or
  pass repeat/recursion counts
- tuner / custom texture uniforms (`u_param`, `u_tex`, ...) stay zero/black
- GLSL ES 3.00 compiled as 3.30 core; legacy "100" shaders get the site's
  light conversion (`gl_FragColor` -> `fragColor`, `texture2D` -> `texture`)
- `language` must be `glsl` (no WGSL)
- the keyless path uses the site's public backend key and is best-effort; it
  can break if fragcoord.xyz changes its backend

## Install

    pip install moderngl numpy

Respect the license of each shader (many carry an SPDX tag in their source).
