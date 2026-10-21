#!/usr/bin/env python3
"""Decode captured gen-1 Siri Remote audio frames (one hex payload per line) to a WAV."""
import ctypes, sys, wave

opus = ctypes.CDLL("libopus.so.0")
opus.opus_decoder_create.restype = ctypes.c_void_p
opus.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                             ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
RATE = 48000
err = ctypes.c_int()
dec = opus.opus_decoder_create(RATE, 1, ctypes.byref(err))
pcm = (ctypes.c_int16 * 5760)()

out = wave.open(sys.argv[2], "wb")
out.setnchannels(1); out.setsampwidth(2); out.setframerate(RATE)
bad = total = 0
for line in open(sys.argv[1]):
    d = bytes.fromhex(line.strip())
    frame = d[7:7 + d[6]]
    n = opus.opus_decode(dec, frame, len(frame), pcm, 5760, 0)
    total += 1
    if n < 0:
        bad += 1
        continue
    out.writeframes(bytes(pcm)[: n * 2])
out.close()
print(f"{total} frames, {bad} decode errors, samples/frame={n}")
