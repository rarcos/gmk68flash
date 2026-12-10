#!/usr/bin/env python3
"""Write the GMK68's VIA lighting menu into its VIA definition (a VIA JSON file).

Effect numbers are the firmware's: QMK numbers only the enabled effects, in
rgb_matrix_effects.inc order, so they are computed from a build's
info_config.h. Each effect is classified by what its QMK source reads:

  Color            uses the colour picker (hue and saturation)
  Color or rainbow gradients: the hue spread is the speed value, so 0 gives
                   one colour and higher values a rainbow
  Rainbow          sets the hue itself; only saturation matters (the
                   Splash ripples only shift the hue they are given)
  Random colors    random hue and saturation; colour settings unused
  Fixed colors     the effect's own colours (heat map, green rain)

Usage: gen_via_lighting.py VIA_JSON INFO_CONFIG_H
  VIA_JSON is the VIA definition to update; it is kept in neither QMK nor
  the VIA userspace. INFO_CONFIG_H is the header the via build generates:
  QMK_TREE/.build/obj_zuoya_gmk68_via/src/info_config.h
It rewrites the "menus" of VIA_JSON and prints the effect list.
"""
import json, re, sys

p, cfg = sys.argv[1], sys.argv[2]
# The QMK tree is the one the build ran in: INFO_CONFIG_H is under its .build.
if '/.build/' not in cfg:
    sys.exit('INFO_CONFIG_H must be the one under QMK_TREE/.build/')
qmk = cfg[:cfg.index('/.build/')]

NAMES = {
    'SOLID_COLOR': 'Solid Color', 'ALPHAS_MODS': 'Alphas/Mods (two colors)',
    'GRADIENT_UP_DOWN': 'Gradient Up/Down', 'GRADIENT_LEFT_RIGHT': 'Gradient Left/Right',
    'BREATHING': 'Breathing', 'BAND_SAT': 'Band (saturation)', 'BAND_VAL': 'Band (brightness)',
    'BAND_PINWHEEL_SAT': 'Pinwheel Band (saturation)', 'BAND_PINWHEEL_VAL': 'Pinwheel Band (brightness)',
    'BAND_SPIRAL_SAT': 'Spiral Band (saturation)', 'BAND_SPIRAL_VAL': 'Spiral Band (brightness)',
    'CYCLE_ALL': 'Cycle All', 'CYCLE_LEFT_RIGHT': 'Cycle Left/Right', 'CYCLE_UP_DOWN': 'Cycle Up/Down',
    'RAINBOW_MOVING_CHEVRON': 'Moving Chevron', 'CYCLE_OUT_IN': 'Cycle Out/In',
    'CYCLE_OUT_IN_DUAL': 'Cycle Out/In Dual', 'CYCLE_PINWHEEL': 'Cycle Pinwheel', 'CYCLE_SPIRAL': 'Cycle Spiral',
    'DUAL_BEACON': 'Dual Beacon', 'RAINBOW_BEACON': 'Beacon', 'RAINBOW_PINWHEELS': 'Pinwheels',
    'RAINDROPS': 'Raindrops', 'JELLYBEAN_RAINDROPS': 'Jellybean Raindrops',
    'HUE_BREATHING': 'Hue Breathing', 'HUE_PENDULUM': 'Hue Pendulum', 'HUE_WAVE': 'Hue Wave',
    'PIXEL_RAIN': 'Pixel Rain', 'PIXEL_FLOW': 'Pixel Flow', 'PIXEL_FRACTAL': 'Pixel Fractal',
    'TYPING_HEATMAP': 'Typing Heatmap', 'DIGITAL_RAIN': 'Digital Rain',
    'SOLID_REACTIVE_SIMPLE': 'Reactive Simple', 'SOLID_REACTIVE': 'Reactive',
    'SOLID_REACTIVE_WIDE': 'Reactive Wide', 'SOLID_REACTIVE_MULTIWIDE': 'Reactive Multi Wide',
    'SOLID_REACTIVE_CROSS': 'Reactive Cross', 'SOLID_REACTIVE_MULTICROSS': 'Reactive Multi Cross',
    'SOLID_REACTIVE_NEXUS': 'Reactive Nexus', 'SOLID_REACTIVE_MULTINEXUS': 'Reactive Multi Nexus',
    'SPLASH': 'Splash (rainbow ripples)', 'MULTISPLASH': 'Multi Splash (rainbow ripples)',
    'SOLID_SPLASH': 'Solid Splash', 'SOLID_MULTISPLASH': 'Solid Multi Splash',
    'STARLIGHT': 'Starlight', 'STARLIGHT_DUAL_SAT': 'Starlight Dual Saturation',
    'STARLIGHT_DUAL_HUE': 'Starlight Dual Hue', 'RIVERFLOW': 'Riverflow',
    'FLOWER_BLOOMING': 'Flower Blooming', 'STARLIGHT_SMOOTH': 'Starlight Smooth',
}
GROUP = {n: 'Color' for n in NAMES}
GROUP.update({n: 'Color or rainbow' for n in ('GRADIENT_UP_DOWN', 'GRADIENT_LEFT_RIGHT')})
GROUP.update({n: 'Rainbow' for n in ('CYCLE_ALL', 'CYCLE_LEFT_RIGHT', 'CYCLE_UP_DOWN', 'RAINBOW_MOVING_CHEVRON',
                                     'CYCLE_OUT_IN', 'CYCLE_OUT_IN_DUAL', 'CYCLE_PINWHEEL', 'CYCLE_SPIRAL',
                                     'DUAL_BEACON', 'RAINBOW_BEACON', 'RAINBOW_PINWHEELS', 'FLOWER_BLOOMING',
                                     'SPLASH', 'MULTISPLASH')})
GROUP.update({n: 'Random colors' for n in ('JELLYBEAN_RAINDROPS', 'PIXEL_RAIN', 'PIXEL_FLOW')})
GROUP.update({n: 'Fixed colors' for n in ('TYPING_HEATMAP', 'DIGITAL_RAIN')})
NO_SPEED = {'SOLID_COLOR', 'TYPING_HEATMAP', 'DIGITAL_RAIN'}

enabled = set(re.findall(r'#define ENABLE_RGB_MATRIX_(\w+)', open(cfg).read()))
d = qmk + '/quantum/rgb_matrix/animations/'
ids = {}
for h in re.findall(r'#include "(\w+\.h)"', open(d + 'rgb_matrix_effects.inc').read()):
    for name in re.findall(r'RGB_MATRIX_EFFECT\((\w+)\)', open(d + h).read()):
        if name == 'SOLID_COLOR' or name in enabled:
            ids[name] = len(ids) + 1
missing = [n for n in ids if n not in NAMES]
assert not missing, 'unclassified effects: %s' % missing

def when(names):
    return ' || '.join('{id_qmk_rgb_matrix_effect} == %d' % ids[n] for n in names if n in ids)

# Off first, then the effects by name, each "Multi" effect right after its
# single-key counterpart; the controls shown follow the group.
def sort_key(option):
    name = option[0].lower()
    return (name.replace('multi ', ''), 'multi ' in name)

options = [['Off', 0]] + sorted(([NAMES[n], ids[n]] for n in ids), key=sort_key)

color = [n for n in ids if GROUP[n] in ('Color', 'Color or rainbow')]
speed = [n for n in ids if n not in NO_SPEED and GROUP[n] != 'Color or rainbow' and n != 'ALPHAS_MODS']
items = [
    {'label': 'Effect', 'type': 'dropdown', 'content': ['id_qmk_rgb_matrix_effect', 3, 2], 'options': options},
    {'showIf': '{id_qmk_rgb_matrix_effect} != 0', 'label': 'Brightness', 'type': 'range', 'options': [0, 255],
     'content': ['id_qmk_rgb_matrix_brightness', 3, 1]},
    {'showIf': when(color), 'label': 'Color', 'type': 'color', 'content': ['id_qmk_rgb_matrix_color', 3, 4]},
    {'showIf': when(n for n in ids if GROUP[n] == 'Rainbow'), 'label': 'Saturation (0 = white)', 'type': 'range',
     'options': [0, 255], 'content': ['id_gmk68_saturation', 0, 1]},
    {'showIf': when(n for n in ids if GROUP[n] == 'Color or rainbow'), 'label': 'Rainbow spread (0 = single color)',
     'type': 'range', 'options': [0, 255], 'content': ['id_qmk_rgb_matrix_effect_speed', 3, 3]},
    {'showIf': when(['ALPHAS_MODS']), 'label': 'Modifier color (hue shift)', 'type': 'range', 'options': [0, 255],
     'content': ['id_qmk_rgb_matrix_effect_speed', 3, 3]},
    {'showIf': when(speed), 'label': 'Speed', 'type': 'range', 'options': [0, 255],
     'content': ['id_qmk_rgb_matrix_effect_speed', 3, 3]},
]
menu = {'label': 'Lighting', 'content': [{'label': 'Backlight', 'content': items}]}

via = json.load(open(p))
via['menus'] = [menu]
open(p, 'w').write(json.dumps(via, indent=2) + '\n')
for o in options: print('%2d  %s' % (o[1], o[0]))
