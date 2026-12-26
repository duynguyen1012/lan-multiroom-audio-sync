"""Lightweight self-contained Stereo IMA-ADPCM 4-bit codec (~387 kbps @ 48kHz).

Uses Python's C-native `audioop.lin2adpcm` when available (~68x faster than pure Python,
<0.1ms per 20ms stereo packet) with an exact bit-identical pure-Python fallback for
Python 3.13+ where `audioop` is removed.

Packet payload format (for N stereo frames):
    - Bytes 0..7 : <hBBhBB header containing pre-block predictor & step index:
                   (pred_l: int16, idx_l: uint8, pad: 0, pred_r: int16, idx_r: uint8, pad: 0)
    - Bytes 8..8+N-1: N bytes, byte[i] = (nibble_l & 0x0F) | ((nibble_r & 0x0F) << 4)
"""

from __future__ import annotations

import struct
import warnings

import numpy as np

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    try:
        import audioop as _audioop
    except ImportError:  # Python 3.13+ fallback
        _audioop = None  # type: ignore[assignment]

USING_C_ACCEL: bool = _audioop is not None

INDEX_TABLE: tuple[int, ...] = (
    -1, -1, -1, -1, 2, 4, 6, 8,
    -1, -1, -1, -1, 2, 4, 6, 8,
)

STEP_TABLE: tuple[int, ...] = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
    19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
    130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
    337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
    876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
    2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
    5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
    15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)

ADPCM_HEADER_STRUCT = struct.Struct("<hBBhBB")
ADPCM_HEADER_SIZE = ADPCM_HEADER_STRUCT.size  # 8 bytes


class StereoImaAdpcmEncoder:
    """Stateful Stereo IMA-ADPCM encoder producing packet-loss-resilient frames."""

    def __init__(self) -> None:
        self.pred_l: int = 0
        self.idx_l: int = 0
        self.pred_r: int = 0
        self.idx_r: int = 0

    def reset(self) -> None:
        self.pred_l = 0
        self.idx_l = 0
        self.pred_r = 0
        self.idx_r = 0

    def encode_stereo_i16(self, frames_i16: np.ndarray) -> bytes:
        """Encode shape (N, 2) int16 stereo frames into 8-byte header + N bytes."""
        if frames_i16.ndim != 2 or frames_i16.shape[1] != 2:
            raise ValueError(f"Expected shape (N, 2), got {frames_i16.shape}")

        n = frames_i16.shape[0]
        if _audioop is not None and (n & 1) == 0 and n > 0:
            header = ADPCM_HEADER_STRUCT.pack(self.pred_l, self.idx_l, 0, self.pred_r, self.idx_r, 0)
            left_bytes = np.ascontiguousarray(frames_i16[:, 0], dtype="<i2").tobytes()
            right_bytes = np.ascontiguousarray(frames_i16[:, 1], dtype="<i2").tobytes()

            bl, (pl, il) = _audioop.lin2adpcm(left_bytes, 2, (self.pred_l, self.idx_l))
            br, (pr, ir) = _audioop.lin2adpcm(right_bytes, 2, (self.pred_r, self.idx_r))

            # audioop packs high nibble = even sample, low nibble = odd sample
            bl_arr = np.frombuffer(bl, dtype=np.uint8)
            br_arr = np.frombuffer(br, dtype=np.uint8)
            out = np.empty(n, dtype=np.uint8)
            out[0::2] = ((bl_arr >> 4) & 0x0F) | (br_arr & 0xF0)
            out[1::2] = (bl_arr & 0x0F) | ((br_arr & 0x0F) << 4)

            self.pred_l = pl
            self.idx_l = il
            self.pred_r = pr
            self.idx_r = ir
            return header + out.tobytes()

        return self._encode_stereo_pure(frames_i16)

    def _encode_stereo_pure(self, frames_i16: np.ndarray) -> bytes:
        """Pure-Python bit-exact fallback encoder."""
        left = frames_i16[:, 0].tolist()
        right = frames_i16[:, 1].tolist()
        n = len(left)

        pred_l = self.pred_l
        idx_l = self.idx_l
        pred_r = self.pred_r
        idx_r = self.idx_r

        header = ADPCM_HEADER_STRUCT.pack(pred_l, idx_l, 0, pred_r, idx_r, 0)
        out = bytearray(n)
        st = STEP_TABLE
        it = INDEX_TABLE

        for i in range(n):
            # Left channel
            step = st[idx_l]
            diff = left[i] - pred_l
            nl = 0
            if diff < 0:
                nl = 8
                diff = -diff
            vp = step >> 3
            if diff >= step:
                nl |= 4
                diff -= step
                vp += step
            step >>= 1
            if diff >= step:
                nl |= 2
                diff -= step
                vp += step
            step >>= 1
            if diff >= step:
                nl |= 1
                vp += step
            pred_l = pred_l - vp if (nl & 8) else pred_l + vp
            if pred_l > 32767:
                pred_l = 32767
            elif pred_l < -32768:
                pred_l = -32768
            idx_l += it[nl]
            if idx_l < 0:
                idx_l = 0
            elif idx_l > 88:
                idx_l = 88

            # Right channel
            step = st[idx_r]
            diff = right[i] - pred_r
            nr = 0
            if diff < 0:
                nr = 8
                diff = -diff
            vp = step >> 3
            if diff >= step:
                nr |= 4
                diff -= step
                vp += step
            step >>= 1
            if diff >= step:
                nr |= 2
                diff -= step
                vp += step
            step >>= 1
            if diff >= step:
                nr |= 1
                vp += step
            pred_r = pred_r - vp if (nr & 8) else pred_r + vp
            if pred_r > 32767:
                pred_r = 32767
            elif pred_r < -32768:
                pred_r = -32768
            idx_r += it[nr]
            if idx_r < 0:
                idx_r = 0
            elif idx_r > 88:
                idx_r = 88

            out[i] = nl | (nr << 4)

        self.pred_l = pred_l
        self.idx_l = idx_l
        self.pred_r = pred_r
        self.idx_r = idx_r
        return header + bytes(out)


def decode_stereo_adpcm(payload: bytes) -> np.ndarray:
    """Reference decoder returning shape (N, 2) int16 stereo array (matches JS decoder bit-for-bit)."""
    if len(payload) < ADPCM_HEADER_SIZE:
        raise ValueError("ADPCM payload shorter than 8-byte header")

    pred_l, idx_l, _pad_l, pred_r, idx_r, _pad_r = ADPCM_HEADER_STRUCT.unpack_from(payload, 0)
    idx_l = max(0, min(88, idx_l))
    idx_r = max(0, min(88, idx_r))

    data = payload[ADPCM_HEADER_SIZE:]
    n = len(data)
    out = np.empty((n, 2), dtype="<i2")
    st = STEP_TABLE
    it = INDEX_TABLE

    for i in range(n):
        b = data[i]
        nl = b & 0x0F
        nr = (b >> 4) & 0x0F

        step = st[idx_l]
        vp = step >> 3
        if nl & 4:
            vp += step
        if nl & 2:
            vp += step >> 1
        if nl & 1:
            vp += step >> 2
        pred_l = pred_l - vp if (nl & 8) else pred_l + vp
        if pred_l > 32767:
            pred_l = 32767
        elif pred_l < -32768:
            pred_l = -32768
        idx_l += it[nl]
        if idx_l < 0:
            idx_l = 0
        elif idx_l > 88:
            idx_l = 88

        step = st[idx_r]
        vp = step >> 3
        if nr & 4:
            vp += step
        if nr & 2:
            vp += step >> 1
        if nr & 1:
            vp += step >> 2
        pred_r = pred_r - vp if (nr & 8) else pred_r + vp
        if pred_r > 32767:
            pred_r = 32767
        elif pred_r < -32768:
            pred_r = -32768
        idx_r += it[nr]
        if idx_r < 0:
            idx_r = 0
        elif idx_r > 88:
            idx_r = 88

        out[i, 0] = pred_l
        out[i, 1] = pred_r

    return out
