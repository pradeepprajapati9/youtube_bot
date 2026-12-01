"""Original procedural background sound (no copyright), synced to scene boundaries.

mood "dark":   drone + wind, whoosh per scene, rising heartbeat, stinger on the twist.
mood "bright": soft warm pad, light whoosh per scene, chime on the ending.
"""
import wave
import subprocess
import numpy as np
import imageio_ffmpeg

SR = 44100
_rng = np.random.default_rng(7)


def _smooth(x, n):
    return np.convolve(x, np.ones(n) / n, mode="same")


def _env(n, a, r):
    e = np.ones(n)
    a, r = int(a * SR), int(r * SR)
    if a:
        e[:a] = np.linspace(0, 1, a)
    if r:
        e[-r:] = np.linspace(1, 0, r)
    return e


def _t(d):
    return np.arange(int(d * SR)) / SR


def _drone(total):
    t = _t(total)
    lfo = 0.6 + 0.4 * np.sin(2 * np.pi * 0.07 * t)
    x = (np.sin(2 * np.pi * 55 * t) + 0.6 * np.sin(2 * np.pi * 58.3 * t)
         + 0.35 * np.sin(2 * np.pi * 82.4 * t) + 0.2 * np.sin(2 * np.pi * 110.6 * t))
    wind = _smooth(_rng.standard_normal(len(t)), 60) * (0.5 + 0.5 * np.sin(2 * np.pi * 0.11 * t + 1))
    return (0.22 * x * lfo + 0.9 * wind) * _env(len(t), 2.0, 2.5)


def _pad(total):
    # warm major chord (C-E-G-C) with slow swell
    t = _t(total)
    lfo = 0.7 + 0.3 * np.sin(2 * np.pi * 0.1 * t)
    x = sum(np.sin(2 * np.pi * f * t) * g for f, g in ((130.8, 1), (164.8, .7), (196, .6), (261.6, .4)))
    return 0.25 * x * lfo * _env(len(t), 2.0, 2.5)


def _whoosh(d=0.9):
    n = int(d * SR)
    k = np.linspace(0, 1, n)
    noise = _rng.standard_normal(n)
    return (_smooth(noise, 40) * (1 - k) + _smooth(noise, 6) * k) * np.sin(np.pi * k) ** 2 * 1.4


def _thump(d=0.18, f=48):
    t = _t(d)
    return np.sin(2 * np.pi * f * t * (1 - 0.4 * t / d)) * np.exp(-t * 22)


def _heartbeat(d, bpm):
    out = np.zeros(int(d * SR))
    b = _thump()
    for s in np.arange(0, d - 0.5, 60 / bpm):
        for off, g in ((0, 1.0), (0.26, 0.7)):
            i = int((s + off) * SR)
            out[i:i + len(b)] += g * b[:len(out) - i]
    return out


def _stinger(d=2.8):
    t = _t(d)
    tones = sum(np.sin(2 * np.pi * f * t) for f in (220, 233.1, 311.1, 466.2))
    hit = _smooth(_rng.standard_normal(len(t)), 3) * np.exp(-t * 9)
    return (0.25 * tones * np.exp(-t * 1.1) + 0.8 * hit) * _env(len(t), 0.005, 0.6)


def _chime(d=2.5):
    t = _t(d)
    return sum(np.sin(2 * np.pi * f * t) * np.exp(-t * k) for f, k in ((1046.5, 2.5), (1318.5, 3), (1568, 3.5))) * 0.4


def _place(buf, clip, at, gain):
    i = max(0, int(at * SR))
    j = min(len(buf), i + len(clip))
    if i < len(buf):
        buf[i:j] += gain * clip[:j - i]


def make(durations, wav_path, mood="dark"):
    """Write a stereo WAV that follows the given scene durations."""
    n = len(durations)
    total = sum(durations) + 0.5
    starts = np.cumsum([0] + list(durations[:-1]))
    dark = mood == "dark"
    mix = 0.55 * (_drone(total) if dark else _pad(total))
    for k, s in enumerate(starts):
        if k:
            _place(mix, _whoosh(), s - 0.45, 0.95 if dark else 0.45)
    if dark:
        # heartbeat over the middle (suspense) scenes, faster each scene
        mid = list(range(max(1, n // 3), n - 1))
        for idx, k in enumerate(mid):
            _place(mix, _heartbeat(durations[k], 70 + 12 * idx), starts[k], 1.4)
        _place(mix, _stinger(), starts[-1] + 0.15, 0.9)
    else:
        _place(mix, _chime(), starts[-1] + 0.15, 0.9)
    mix = mix / (np.abs(mix).max() + 1e-9) * 0.9
    st = (np.stack([mix, np.roll(mix, 300)], axis=1) * 32767).astype(np.int16)
    with wave.open(wav_path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(st.tobytes())
    return wav_path


def mix_into(video_in, wav_path, video_out, level=0.70):
    """Lay the soundtrack under the video's narration (video stream copied as-is)."""
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
                    "-i", video_in, "-i", wav_path, "-filter_complex",
                    f"[1:a]volume={level}[b];[0:a][b]amix=inputs=2:duration=first:normalize=0,"
                    f"alimiter=limit=0.95[a]",
                    "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                    video_out], check=True)
    return video_out
