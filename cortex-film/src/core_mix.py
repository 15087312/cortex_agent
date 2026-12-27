"""Retime the original soundtrack cues for the Cortex core capabilities cut."""
from pathlib import Path

import numpy as np
from scipy.io import wavfile

RATE = 48_000

def frames(seconds):
    return round(seconds * RATE)

def read_stem(seconds):
    path = next(Path("audio").glob(f"music-{seconds}s-*.wav"))
    rate, sound = wavfile.read(path)
    if rate != RATE or sound.shape != (frames(seconds), 2):
        raise ValueError(f"{path.name} must be a {seconds}s stereo WAV at {RATE} Hz")
    return sound.astype(float) / 32768

score = read_stem(48)
foley = read_stem(18)

def place_effect(destination, source_start, source_end, gain_db):
    clip = foley[frames(source_start):frames(source_end)].copy()
    for fade_secs, start in ((0.008, True), (0.095, False)):
        length = frames(fade_secs)
        fade = np.sin(np.linspace(0, np.pi / 2, length)) ** 2
        if start:
            clip[:length] *= fade[:, None]
        else:
            clip[-length:] *= fade[::-1, None]
    offset = frames(destination)
    score[offset:offset + len(clip)] += clip * 10 ** (gain_db / 20)

# Cues start at the incoming frame or just before the cut.
for cue in (
    (0.06, 0.02, 1.94, 1),
    (2.02, 10.49, 10.79, -5),
    (3.915, 1.96, 2.64, -3),
    (4.015, 4.0, 4.93, -4),
    (6.34, 16.25, 17.99, 2),
    (7.97, 4.0, 4.95, 0),
    (8.95, 11.99, 13.35, 3),
    (11.85, 0.7, 1.99, 3),
    (15.95, 4.01, 4.84, -3),
    (16.49, 10.49, 10.79, -7),
    (16.77, 10.79, 11.02, -7),
    (17.08, 11.09, 11.42, -7),
    (21.95, 0.44, 1.87, 2),
    (23.93, 4.01, 4.62, -3),
    (26.06, 10.48, 10.79, -7),
    (27.84, 11.98, 13.32, 6),
    (32.06, 10.48, 10.8, -8),
    (34.15, 16.13, 17.99, 4),
    (35.95, 4.0, 4.94, 1),
    (40.04, 12.0, 13.5, 6),
    (43.95, 4.0, 4.96, 1),
):
    place_effect(*cue)

score *= .953
hot = abs(score) > .81
score[hot] = np.sign(score[hot]) * (.81 + .065 * np.tanh((abs(score[hot]) - .81) / .065))
score[-frames(.25):] *= np.linspace(1., 0., frames(.25))[:, None]
wavfile.write("work/core/score.wav", RATE, np.round(score * 32767).astype("int16"))
