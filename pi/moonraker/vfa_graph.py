#!/usr/bin/env python3
# Draws a VFA_MOTORS_GRAPH result for one motor: its ripple across speeds
# before and after calibration, per harmonic and direction, and how much each
# harmonic changed. Reads the two sweeps the macro leaves in /tmp
# (mclib_ripple_<stepper>_before.csv and _after.csv, written by Kalico's
# MCLIB_RIPPLE_SWEEP). Pillow draws it, with shaper_graph.py's helpers.
import argparse
import csv
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shaper_graph import (Image, ImageDraw, font, text, text_tile, styled_line,
                          CYCLE, LIGHT)

W, H = 1500, 1300
# the legend sits right of the ripple plots, clear of their lines
LEFT, RIGHT = 130, 340
MINOR = (236, 236, 236)
BEFORE_BAR = (190, 190, 190)
COLOURS = {1: CYCLE[0], 2: CYCLE[1], 4: CYCLE[2], 6: CYCLE[3], 8: CYCLE[4],
           3: CYCLE[5], 5: (227, 119, 194), 7: (127, 127, 127)}
MOTORS = {'stepper_x': 'X motor (stepper_x)', 'stepper_y': 'Y motor (stepper_y)'}
# A reading under this many times its noise level is noise, not ripple
# (MIN_SNR in Kalico's mclib_ripple)
MIN_SNR = 3.


def name(k):
    return '%dx ripple' % k


def read_sweep(path):
    # {(direction, harmonic): [(speed, nm, noise nm)]} from a sweep CSV
    if not os.path.exists(path):
        return None
    rows = {}
    with open(path) as f:
        for r in csv.DictReader(f):
            key = (r['direction'], int(r['harmonic']))
            rows.setdefault(key, []).append(
                (float(r['speed']), float(r['disp_nm']), float(r['noise_nm'])))
    for points in rows.values():
        points.sort()
    return rows or None


def above_noise(points):
    return sum(max(v - n, 0.) for _, v, n in points)


def log_axes(img, d, box, xmax, top, small, xlabel, ylabel):
    # 0..xmax by 1..top nm (log), a line per decade and its 2-9 steps;
    # returns the mappers
    x0, y0, x1, y1 = box
    lo, hi = 0, max(1, int(math.ceil(math.log10(max(top, 10.)))))

    def px(v):
        return x0 + (x1 - x0) * v / xmax

    def py(v):
        e = math.log10(min(max(v, 1.), 10. ** hi))
        return y1 - (y1 - y0) * (e - lo) / (hi - lo)

    for e in range(lo, hi):
        for m in range(2, 10):
            d.line([(x0, py(m * 10. ** e)), (x1, py(m * 10. ** e))], fill=MINOR)
    for e in range(lo, hi + 1):
        d.line([(x0, py(10. ** e)), (x1, py(10. ** e))], fill=LIGHT)
        text(img, (x0 - 8, py(10. ** e)), '%g' % 10. ** e, small, 'rm')
    step = 10 if xmax <= 150 else 20
    for i in range(int(xmax / step) + 1):
        v = i * step
        d.line([(px(v), y0), (px(v), y1)], fill=LIGHT)
        text(img, (px(v), y1 + 8), '%g' % v, small, 'mt')
    d.rectangle([x0, y0, x1, y1], outline='black')
    text(img, ((x0 + x1) / 2, y1 + 34), xlabel, small, 'mt')
    text(img, (x0 - 80, (y0 + y1) / 2), ylabel, small, 'mm', 90)
    return px, py


def box_legend(img, d, entries, small, right, top):
    # entries: (label, colour or None, style); framed, at the top right
    pad, line_w, gap = 10, 44, 8
    tiles = [text_tile(label, small) for label, _, _ in entries]
    row_h = [max(t.height, 14) + 6 for t in tiles]
    width = pad * 2 + line_w + gap + max(t.width for t in tiles)
    bx, by = right - 10 - width, top + 10
    d.rounded_rectangle([bx, by, bx + width, by + pad * 2 + sum(row_h)], radius=6,
                        fill=(255, 255, 255), outline=LIGHT)
    y = by + pad
    for (label, colour, style), tile, h in zip(entries, tiles, row_h):
        cy = y + h / 2
        if style == 'hollow':
            d.ellipse([bx + pad + line_w / 2 - 5, cy - 5, bx + pad + line_w / 2 + 5, cy + 5],
                      outline=colour, width=2, fill='white')
        elif colour is not None:
            styled_line(d, [(bx + pad, cy), (bx + pad + line_w, cy)], colour, 3, style)
        img.paste((0, 0, 0), (int(bx + pad + line_w + gap), int(y + (h - tile.height) / 2)), tile)
        y += h


def ripple_panel(img, d, box, sweeps, direction, harmonics, top, small, normal, title):
    text(img, (box[0], box[1] - 12), title, normal, 'lb')
    xmax = max(p[0] for s in sweeps.values() for (dr, _), pts in s.items()
               if dr == direction for p in pts)
    xmax = 10 * math.ceil(xmax / 10.)
    px, py = log_axes(img, d, box, xmax, top, small, 'Motor speed, mm/s',
                      'Ripple, nm (log)')
    for k in harmonics:
        colour = COLOURS.get(k, (0, 0, 0))
        for label, style in (('before', 'dotted'), ('after', 'solid')):
            points = (sweeps.get(label) or {}).get((direction, k))
            if not points:
                continue
            styled_line(d, [(px(v), py(n)) for v, n, _ in points], colour, 3, style)
            if label == 'after':
                for v, n, noise in points:
                    x, y = px(v), py(n)
                    if n >= MIN_SNR * noise:
                        d.ellipse([x - 4, y - 4, x + 4, y + 4], fill=colour)
                    else:
                        d.ellipse([x - 5, y - 5, x + 5, y + 5], outline=colour, width=2,
                                  fill='white')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('stepper')
    p.add_argument('--data-dir', default='/tmp')
    p.add_argument('--out-dir', required=True)
    a = p.parse_args()
    base = os.path.join(a.data_dir, 'mclib_ripple_%s_' % a.stepper)
    sweeps = {'before': read_sweep(base + 'before.csv'),
              'after': read_sweep(base + 'after.csv')}
    if not sweeps['before'] and not sweeps['after']:
        sys.exit('No VFA sweeps for %s in %s; run VFA_MOTORS_GRAPH first'
                 % (a.stepper, a.data_dir))
    harmonics = sorted({k for s in sweeps.values() if s for _, k in s})
    top = max(n for s in sweeps.values() if s for pts in s.values() for _, n, _ in pts)

    img = Image.new('RGB', (W, H), 'white')
    d = ImageDraw.Draw(img)
    small, normal, big = font(15), font(18), font(24)
    x0, x1 = LEFT, W - RIGHT
    text(img, (W / 2, 28), 'VFA calibration: %s' % MOTORS.get(a.stepper, a.stepper),
         big, 'mt')
    # When the sweeps were measured, from the newest of their files
    measured = max(os.path.getmtime(base + n + '.csv') for n in ('before', 'after')
                   if os.path.exists(base + n + '.csv'))
    text(img, (W - 20, 20), 'OpenCreator  %s'
         % time.strftime('%Y-%m-%d %H:%M', time.localtime(measured)), small, 'rt')

    # Ripple across speeds, one panel per direction
    present = {k: v for k, v in sweeps.items() if v}
    box1 = (x0, 110, x1, 430)
    box2 = (x0, box1[3] + 110, x1, box1[3] + 430)
    ripple_panel(img, d, box1, present, 'forward', harmonics, top, small, normal,
                 'Forward: ripple at each speed (lower is better)')
    ripple_panel(img, d, box2, present, 'reverse', harmonics, top, small, normal,
                 'Reverse')
    entries = [(name(k), COLOURS.get(k, (0, 0, 0)), 'solid') for k in harmonics]
    entries += [('before calibration', (90, 90, 90), 'dotted'),
                ('after calibration', (90, 90, 90), 'solid'),
                ('after, within measurement noise', (90, 90, 90), 'hollow')]
    if not sweeps['after']:
        entries.append(('(no "after" sweep was recorded)', None, ''))
    box_legend(img, d, entries, small, W, box1[1] - 10)

    # Each harmonic over every speed and both directions, above its noise
    top3 = box2[3] + 110
    box3 = (x0, top3, W - 60, top3 + 250)
    text(img, (x0, top3 - 12), 'Each ripple over all speeds and both directions, above '
         'the noise level', normal, 'lb')
    stats = []
    for k in harmonics:
        b = sum(above_noise(pts) for (_, h), pts in (sweeps['before'] or {}).items() if h == k)
        f = sum(above_noise(pts) for (_, h), pts in (sweeps['after'] or {}).items() if h == k)
        stats.append((k, b, f))
    ymax = max([max(b, f) for _, b, f in stats] + [1.])
    ytop = 10 ** math.ceil(math.log10(ymax * 1.15))
    if ytop / 2 >= ymax * 1.15:
        ytop /= 2

    def py3(v):
        return box3[3] - (box3[3] - box3[1]) * v / ytop

    for i in range(5):
        v = ytop * i / 4
        d.line([(box3[0], py3(v)), (box3[2], py3(v))], fill=LIGHT)
        text(img, (box3[0] - 8, py3(v)), '%g' % v, small, 'rm')
    d.rectangle(box3, outline='black')
    text(img, (box3[0] - 80, (box3[1] + box3[3]) / 2), 'nm, summed', small, 'mm', 90)
    slot = (box3[2] - box3[0]) / max(len(stats), 1)
    bar = min(70, slot / 4)
    for i, (k, b, f) in enumerate(stats):
        cx = box3[0] + slot * (i + 0.5)
        d.rectangle([cx - bar - 4, py3(b), cx - 4, box3[3]], fill=BEFORE_BAR)
        d.rectangle([cx + 4, py3(f), cx + bar + 4, box3[3]], fill=COLOURS.get(k, (0, 0, 0)))
        if b <= 0 and f <= 0:
            label = 'in the noise'
        elif b <= 0:
            label = 'new above noise'
        else:
            change = round((1 - f / b) * 100)
            label = '%d%% less' % change if change >= 0 else '%d%% more' % -change
        text(img, (cx, py3(max(b, f)) - 8), label, normal, 'mb')
        text(img, (cx - bar / 2 - 4, box3[3] + 8), 'before', small, 'mt')
        text(img, (cx + bar / 2 + 4, box3[3] + 8), 'after', small, 'mt')
        text(img, (cx, box3[3] + 32), name(k), normal, 'mt')

    os.makedirs(a.out_dir, exist_ok=True)
    out = os.path.join(a.out_dir, 'vfa_%s.png' % a.stepper)
    img.save(out)
    print('Graph saved to %s' % out)


if __name__ == '__main__':
    main()
