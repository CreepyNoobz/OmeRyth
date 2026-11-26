"""
================================================================================
OmeRyth — Séparation Vocale Neuronale Haute Fidélité (BS-RoFormer)
================================================================================
Ce composant implémente le moteur de séparation vocale basé sur l'architecture
BS-RoFormer (Band-Split RoPE Transformer — lucidrains/BS-RoFormer) avec les
poids pré-entraînés ViperX (model_bs_roformer_ep_317_sdr_12.9755.ckpt, SDR ~12.98 dB).

Rôle pour le doublage :
- Extraire une version instrumentale / ambiance (no_vocals = original - vocals)
  de qualité studio (sans résidu métallique ni artefact de phase).
- Isoler proprement les voix (vocals) si demandé (pré-isolation avant STT).
- Fonctionne 100% en local après téléchargement unique du checkpoint (~639 Mo)
  dans whisper/cache/bs_roformer/.
================================================================================
"""

from __future__ import annotations

import argparse
from functools import partial
import math
import os
import subprocess
import sys
import tempfile
import urllib.request
import warnings
from typing import Callable, List, Optional, Tuple

import numpy as np
import torch
from torch import Tensor, einsum, nn
from torch.nn import Module, ModuleList
import torch.nn.functional as F
from einops import pack, rearrange, repeat, unpack

# Forcer l'encodage UTF-8 sur stdout/stderr sous Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

warnings.filterwarnings("ignore")

os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ffmpeg_dir = os.path.join(base_dir, "ffmpeg")
if os.path.exists(ffmpeg_dir):
    os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")


# ─────────────────────────────────────────────────────────────────────────────
# Protocole de communication IPC avec OmeRyth (Java)
# ─────────────────────────────────────────────────────────────────────────────

def print_progress(step: int, total: int, message: str):
    print(f"PROGRESS:{step}:{total}:{message}", flush=True)


def print_error(message: str):
    print(f"ERROR:{message}", flush=True)


def print_info(message: str):
    print(f"INFO:{message}", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
# Configuration ViperX BS-RoFormer (model_bs_roformer_ep_317_sdr_12.9755)
# ─────────────────────────────────────────────────────────────────────────────

DEFAULT_FREQS_PER_BANDS: Tuple[int, ...] = (
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    2, 2, 2, 2,
    4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4,
    12, 12, 12, 12, 12, 12, 12, 12,
    24, 24, 24, 24, 24, 24, 24, 24,
    48, 48, 48, 48, 48, 48, 48, 48,
    128, 129,
)

VIPERX_1297_CONFIG = {
    "ckpt_filename": "model_bs_roformer_ep_317_sdr_12.9755.ckpt",
    "hf_repo": "Eddycrack864/Music-Source-Separation-Training",
    "urls": [
        "https://huggingface.co/Eddycrack864/Music-Source-Separation-Training/resolve/main/model_bs_roformer_ep_317_sdr_12.9755.ckpt",
        "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/model_bs_roformer_ep_317_sdr_12.9755.ckpt",
    ],
    "sample_rate": 44100,
    "chunk_size": 352800,
    "model": {
        "dim": 512,
        "depth": 12,
        "stereo": True,
        "num_stems": 1,
        "time_transformer_depth": 1,
        "freq_transformer_depth": 1,
        "linear_transformer_depth": 0,
        "freqs_per_bands": DEFAULT_FREQS_PER_BANDS,
        "dim_head": 64,
        "heads": 8,
        "attn_dropout": 0.1,
        "ff_dropout": 0.1,
        "flash_attn": True,
        "dim_freqs_in": 1025,
        "stft_n_fft": 2048,
        "stft_hop_length": 441,
        "stft_win_length": 2048,
        "stft_normalized": False,
        "zero_dc": True,
        "mask_estimator_depth": 2,
        "mlp_expansion_factor": 4,
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# Implémentation autonome fidèle de lucidrains/BS-RoFormer + RotaryEmbedding
# ─────────────────────────────────────────────────────────────────────────────

def _exists(val) -> bool:
    return val is not None


def _default(v, d):
    return v if _exists(v) else d


def _pack_one(t: Tensor, pattern: str):
    return pack([t], pattern)


def _unpack_one(t: Tensor, ps, pattern: str) -> Tensor:
    return unpack(t, ps, pattern)[0]


def rotate_half(x: Tensor) -> Tensor:
    """Rotation entrelacée par paires adjacentes exacte de rotary-embedding-torch."""
    x = rearrange(x, "... (d r) -> ... d r", r=2)
    x1, x2 = x.unbind(dim=-1)
    x = torch.stack((-x2, x1), dim=-1)
    return rearrange(x, "... d r -> ... (d r)")


def apply_rotary_emb(freqs: Tensor, t: Tensor, seq_dim: int = -2) -> Tensor:
    dtype = t.dtype
    with torch.amp.autocast("cuda", enabled=False):
        t_f = t.float()
        freqs_f = freqs.float()
        if t_f.ndim == 3:
            seq_len = t_f.shape[seq_dim]
            freqs_f = freqs_f[-seq_len:]
        rot_dim = freqs_f.shape[-1]
        t_left = t_f[..., :0]
        t_middle = t_f[..., :rot_dim]
        t_right = t_f[..., rot_dim:]
        t_transformed = (t_middle * freqs_f.cos()) + (rotate_half(t_middle) * freqs_f.sin())
        out = torch.cat((t_left, t_transformed, t_right), dim=-1)
    return out.type(dtype)


class RotaryEmbedding(Module):
    """Implémentation autonome compatible state_dict avec lucidrains/rotary-embedding-torch."""

    def __init__(self, dim: int, theta: float = 10000.0, cache_max_seq_len: int = 8192):
        super().__init__()
        freqs = 1.0 / (theta ** (torch.arange(0, dim, 2)[: (dim // 2)].float() / dim))
        self.cache_max_seq_len = cache_max_seq_len
        self.register_buffer("cached_freqs", torch.zeros(cache_max_seq_len, dim), persistent=False)
        self.cached_freqs_seq_len = 0
        self.freqs = nn.Parameter(freqs, requires_grad=False)
        self.register_buffer("dummy", torch.tensor(0), persistent=False)

    def forward(self, t: Tensor, seq_len: Optional[int] = None) -> Tensor:
        should_cache = seq_len is not None and seq_len <= self.cache_max_seq_len
        if should_cache and self.cached_freqs_seq_len >= seq_len and self.cached_freqs.device == t.device:
            return self.cached_freqs[:seq_len].detach()

        with torch.amp.autocast("cuda", enabled=False):
            freqs = einsum("..., f -> ... f", t.float(), self.freqs.float())
            freqs = repeat(freqs, "... n -> ... (n r)", r=2)

        if should_cache:
            if self.cached_freqs.device != freqs.device or self.cached_freqs.dtype != freqs.dtype:
                self.cached_freqs = self.cached_freqs.to(device=freqs.device, dtype=freqs.dtype)
            self.cached_freqs[:seq_len] = freqs.detach()
            self.cached_freqs_seq_len = seq_len
        return freqs

    def rotate_queries_or_keys(self, t: Tensor, seq_dim: int = -2) -> Tensor:
        seq_len = t.shape[seq_dim]
        seq = torch.arange(seq_len, device=t.device, dtype=torch.float32)
        freqs = self.forward(seq, seq_len=seq_len)
        return apply_rotary_emb(freqs, t, seq_dim=seq_dim)


class RMSNorm(Module):
    def __init__(self, dim: int):
        super().__init__()
        self.scale = dim ** 0.5
        self.gamma = nn.Parameter(torch.ones(dim))

    def forward(self, x: Tensor) -> Tensor:
        return F.normalize(x, dim=-1) * self.scale * self.gamma


class FeedForward(Module):
    def __init__(self, dim: int, mult: int = 4, dropout: float = 0.0):
        super().__init__()
        dim_inner = int(dim * mult)
        self.net = nn.Sequential(
            RMSNorm(dim),
            nn.Linear(dim, dim_inner),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(dim_inner, dim),
            nn.Dropout(dropout),
        )

    def forward(self, x: Tensor) -> Tensor:
        return self.net(x)


try:
    from torch.nn.attention import SDPBackend, sdpa_kernel
    _SDPA_BACKENDS = [
        SDPBackend.CUDNN_ATTENTION,
        SDPBackend.FLASH_ATTENTION,
        SDPBackend.EFFICIENT_ATTENTION,
        SDPBackend.MATH,
    ]
    _HAS_SDPA_KERNEL = True
except Exception:
    _SDPA_BACKENDS = []
    _HAS_SDPA_KERNEL = False


class Attend(Module):
    def __init__(self, dropout: float = 0.0, flash: bool = True, scale: Optional[float] = None):
        super().__init__()
        self.scale = scale
        self.dropout = dropout
        self.attn_dropout = nn.Dropout(dropout)
        self.flash = flash

    def forward(self, q: Tensor, k: Tensor, v: Tensor) -> Tensor:
        if self.flash:
            q_in = q
            if _exists(self.scale):
                default_scale = q.shape[-1] ** -0.5
                q_in = q * (self.scale / default_scale)
            drop_p = self.dropout if self.training else 0.0
            if q.is_cuda and not self.training and _HAS_SDPA_KERNEL:
                try:
                    with sdpa_kernel(_SDPA_BACKENDS, set_priority=True):
                        return F.scaled_dot_product_attention(q_in, k, v, dropout_p=drop_p)
                except Exception:
                    pass
            return F.scaled_dot_product_attention(q_in, k, v, dropout_p=drop_p)

        scale = _default(self.scale, q.shape[-1] ** -0.5)
        sim = einsum("b h i d, b h j d -> b h i j", q, k) * scale
        attn = sim.softmax(dim=-1)
        attn = self.attn_dropout(attn)
        return einsum("b h i j, b h j d -> b h i d", attn, v)


class Attention(Module):
    def __init__(
        self,
        dim: int,
        heads: int = 8,
        dim_head: int = 64,
        dropout: float = 0.0,
        rotary_embed: Optional[RotaryEmbedding] = None,
        flash: bool = True,
    ):
        super().__init__()
        self.heads = heads
        self.scale = dim_head ** -0.5
        dim_inner = heads * dim_head

        self.rotary_embed = rotary_embed
        self.attend = Attend(flash=flash, dropout=dropout)

        self.norm = RMSNorm(dim)
        self.to_qkv = nn.Linear(dim, dim_inner * 3, bias=False)
        self.to_gates = nn.Linear(dim, heads)
        self.to_out = nn.Sequential(
            nn.Linear(dim_inner, dim, bias=False),
            nn.Dropout(dropout),
        )

    def forward(self, x: Tensor) -> Tensor:
        x = self.norm(x)
        q, k, v = rearrange(self.to_qkv(x), "b n (qkv h d) -> qkv b h n d", qkv=3, h=self.heads)

        if _exists(self.rotary_embed):
            q = self.rotary_embed.rotate_queries_or_keys(q)
            k = self.rotary_embed.rotate_queries_or_keys(k)

        out = self.attend(q, k, v)
        gates = self.to_gates(x)
        out = out * rearrange(gates, "b n h -> b h n 1").sigmoid()
        out = rearrange(out, "b h n d -> b n (h d)")
        return self.to_out(out)


class Transformer(Module):
    def __init__(
        self,
        *,
        dim: int,
        depth: int,
        dim_head: int = 64,
        heads: int = 8,
        attn_dropout: float = 0.0,
        ff_dropout: float = 0.0,
        ff_mult: int = 4,
        norm_output: bool = True,
        rotary_embed: Optional[RotaryEmbedding] = None,
        flash_attn: bool = True,
    ):
        super().__init__()
        self.layers = ModuleList([])
        for _ in range(depth):
            attn = Attention(
                dim=dim,
                dim_head=dim_head,
                heads=heads,
                dropout=attn_dropout,
                rotary_embed=rotary_embed,
                flash=flash_attn,
            )
            ff = FeedForward(dim=dim, mult=ff_mult, dropout=ff_dropout)
            self.layers.append(ModuleList([attn, ff]))
        self.norm = RMSNorm(dim) if norm_output else nn.Identity()

    def forward(self, x: Tensor) -> Tensor:
        for attn, ff in self.layers:
            x = attn(x) + x
            x = ff(x) + x
        return self.norm(x)


class BandSplit(Module):
    def __init__(self, dim: int, dim_inputs: Tuple[int, ...]):
        super().__init__()
        self.dim_inputs = tuple(dim_inputs)
        self.to_features = ModuleList([])
        for dim_in in self.dim_inputs:
            self.to_features.append(
                nn.Sequential(
                    RMSNorm(dim_in),
                    nn.Linear(dim_in, dim),
                )
            )

    def forward(self, x: Tensor) -> Tensor:
        chunks = x.split(self.dim_inputs, dim=-1)
        outs = [to_feature(split_input) for split_input, to_feature in zip(chunks, self.to_features)]
        return torch.stack(outs, dim=-2)


def _mlp(dim_in: int, dim_out: int, dim_hidden: Optional[int] = None, depth: int = 1, activation=nn.Tanh) -> nn.Sequential:
    dim_hidden = _default(dim_hidden, dim_in)
    net = []
    dims = (dim_in, *((dim_hidden,) * (depth - 1)), dim_out)
    for ind, (layer_dim_in, layer_dim_out) in enumerate(zip(dims[:-1], dims[1:])):
        net.append(nn.Linear(layer_dim_in, layer_dim_out))
        if ind < len(dims) - 2:
            net.append(activation())
    return nn.Sequential(*net)


class MaskEstimator(Module):
    def __init__(self, dim: int, dim_inputs: Tuple[int, ...], depth: int, mlp_expansion_factor: int = 4):
        super().__init__()
        self.dim_inputs = tuple(dim_inputs)
        self.to_freqs = ModuleList([])
        dim_hidden = dim * mlp_expansion_factor
        for dim_in in self.dim_inputs:
            self.to_freqs.append(
                nn.Sequential(
                    _mlp(dim, dim_in * 2, dim_hidden=dim_hidden, depth=depth),
                    nn.GLU(dim=-1),
                )
            )

    def forward(self, x: Tensor) -> Tensor:
        x_bands = x.unbind(dim=-2)
        outs = [mlp(band_features) for band_features, mlp in zip(x_bands, self.to_freqs)]
        return torch.cat(outs, dim=-1)


class BSRoformer(Module):
    def __init__(
        self,
        dim: int,
        *,
        depth: int,
        stereo: bool = False,
        num_stems: int = 1,
        time_transformer_depth: int = 2,
        freq_transformer_depth: int = 2,
        linear_transformer_depth: int = 0,
        freqs_per_bands: Tuple[int, ...] = DEFAULT_FREQS_PER_BANDS,
        dim_head: int = 64,
        heads: int = 8,
        attn_dropout: float = 0.0,
        ff_dropout: float = 0.0,
        flash_attn: bool = True,
        dim_freqs_in: int = 1025,
        stft_n_fft: int = 2048,
        stft_hop_length: int = 441,
        stft_win_length: int = 2048,
        stft_normalized: bool = False,
        zero_dc: bool = True,
        mask_estimator_depth: int = 2,
        mlp_expansion_factor: int = 4,
    ):
        super().__init__()
        self.stereo = stereo
        self.audio_channels = 2 if stereo else 1
        self.num_stems = num_stems
        self.zero_dc = zero_dc

        self.layers = ModuleList([])
        transformer_kwargs = dict(
            dim=dim,
            heads=heads,
            dim_head=dim_head,
            attn_dropout=attn_dropout,
            ff_dropout=ff_dropout,
            flash_attn=flash_attn,
            norm_output=False,
        )

        time_rotary_embed = RotaryEmbedding(dim=dim_head)
        freq_rotary_embed = RotaryEmbedding(dim=dim_head)

        for _ in range(depth):
            tran_modules = [
                Transformer(
                    depth=time_transformer_depth,
                    rotary_embed=time_rotary_embed,
                    **transformer_kwargs,
                ),
                Transformer(
                    depth=freq_transformer_depth,
                    rotary_embed=freq_rotary_embed,
                    **transformer_kwargs,
                ),
            ]
            self.layers.append(ModuleList(tran_modules))

        self.final_norm = RMSNorm(dim)

        self.stft_kwargs = dict(
            n_fft=stft_n_fft,
            hop_length=stft_hop_length,
            win_length=stft_win_length,
            normalized=stft_normalized,
        )
        self.stft_window_fn = partial(torch.hann_window, stft_win_length)

        freqs = torch.stft(
            torch.randn(1, 4096),
            **self.stft_kwargs,
            window=torch.ones(stft_win_length),
            return_complex=True,
        ).shape[1]

        assert len(freqs_per_bands) > 1
        assert sum(freqs_per_bands) == freqs, (
            f"sum(freqs_per_bands) doit égaler {freqs} pour STFT, obtenu {sum(freqs_per_bands)}"
        )

        freqs_per_bands_with_complex = tuple(2 * f * self.audio_channels for f in freqs_per_bands)
        self.band_split = BandSplit(dim=dim, dim_inputs=freqs_per_bands_with_complex)

        self.mask_estimators = ModuleList([])
        for _ in range(num_stems):
            self.mask_estimators.append(
                MaskEstimator(
                    dim=dim,
                    dim_inputs=freqs_per_bands_with_complex,
                    depth=mask_estimator_depth,
                    mlp_expansion_factor=mlp_expansion_factor,
                )
            )

    def forward(self, raw_audio: Tensor) -> Tensor:
        device = raw_audio.device
        if raw_audio.ndim == 2:
            raw_audio = rearrange(raw_audio, "b t -> b 1 t")

        channels = raw_audio.shape[1]
        assert (not self.stereo and channels == 1) or (self.stereo and channels == 2), (
            f"Configuration stereo={self.stereo} incompatible avec channels={channels}"
        )

        raw_audio_packed, batch_audio_channel_packed_shape = _pack_one(raw_audio, "* t")
        with torch.amp.autocast("cuda", enabled=False):
            stft_window = self.stft_window_fn(device=device, dtype=torch.float32)
            stft_repr = torch.stft(
                raw_audio_packed.float(),
                **self.stft_kwargs,
                window=stft_window,
                return_complex=True,
            )
            stft_repr = torch.view_as_real(stft_repr)

        stft_repr = _unpack_one(stft_repr, batch_audio_channel_packed_shape, "* f t c")
        stft_repr = rearrange(stft_repr, "b s f t c -> b (f s) t c")
        x = rearrange(stft_repr, "b f t c -> b t (f c)")

        x = self.band_split(x)

        for time_transformer, freq_transformer in self.layers:
            x = rearrange(x, "b t f d -> b f t d")
            x, ps = pack([x], "* t d")
            x = time_transformer(x)
            x, = unpack(x, ps, "* t d")

            x = rearrange(x, "b f t d -> b t f d")
            x, ps = pack([x], "* f d")
            x = freq_transformer(x)
            x, = unpack(x, ps, "* f d")

        x = self.final_norm(x)
        mask = torch.stack([fn(x) for fn in self.mask_estimators], dim=1)
        mask = rearrange(mask, "b n t (f c) -> b n f t c", c=2)

        with torch.amp.autocast("cuda", enabled=False):
            stft_complex = torch.view_as_complex(rearrange(stft_repr.float(), "b f t c -> b 1 f t c").contiguous())
            mask_complex = torch.view_as_complex(mask.float().contiguous())
            masked_stft = stft_complex * mask_complex
            masked_stft = rearrange(masked_stft, "b n (f s) t -> (b n s) f t", s=self.audio_channels)
            if self.zero_dc:
                masked_stft[:, 0] = 0.0
            recon_audio = torch.istft(
                masked_stft,
                **self.stft_kwargs,
                window=stft_window,
                return_complex=False,
                length=raw_audio.shape[-1],
            )

        return rearrange(recon_audio, "(b n s) t -> b n s t", s=self.audio_channels, n=self.num_stems)


# ─────────────────────────────────────────────────────────────────────────────
# Extraction Audio 44.1kHz Stéréo & Zones Ciblées
# ─────────────────────────────────────────────────────────────────────────────

def extract_audio_44k_stereo(input_path: str) -> Tuple[str, bool]:
    """Extrait ou convertit l'audio source en WAV PCM 16-bit 44.1 kHz stéréo."""
    temp_wav = tempfile.NamedTemporaryFile(suffix="_bsr_44k.wav", delete=False)
    temp_wav.close()
    temp_wav_path = temp_wav.name

    ffmpeg_bin = os.path.join(ffmpeg_dir, "ffmpeg.exe") if os.path.exists(os.path.join(ffmpeg_dir, "ffmpeg.exe")) else "ffmpeg"
    cmd = [
        ffmpeg_bin, "-y",
        "-i", input_path,
        "-vn", "-sn", "-dn",
        "-c:a", "pcm_s16le",
        "-ar", "44100",
        "-ac", "2",
        temp_wav_path,
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode != 0 or not os.path.exists(temp_wav_path) or os.path.getsize(temp_wav_path) == 0:
            raise RuntimeError("FFmpeg n'a pas pu extraire la piste audio 44.1kHz stéréo.")
        return temp_wav_path, True
    except Exception:
        if os.path.exists(temp_wav_path):
            try:
                os.remove(temp_wav_path)
            except Exception:
                pass
        raise


def parse_target_intervals(zones_str: str, total_dur_sec: float, cut_mode: bool = True) -> Optional[List[Tuple[float, float]]]:
    """Convertit les balises 's1-e1,s2-e2' en intervalles à traiter (avec marge de 0.35s)."""
    if not zones_str or not zones_str.strip() or total_dur_sec <= 0:
        return None
    raw_zones: List[Tuple[float, float]] = []
    for part in zones_str.split(","):
        part = part.strip()
        if "-" not in part:
            continue
        try:
            a, b = part.split("-", 1)
            s = max(0.0, min(total_dur_sec, float(a)))
            e = max(0.0, min(total_dur_sec, float(b)))
            if e > s + 0.02:
                raw_zones.append((s, e))
        except Exception:
            continue
    if not raw_zones:
        return None

    raw_zones.sort()
    merged: List[List[float]] = []
    for s, e in raw_zones:
        if not merged or s > merged[-1][1] + 0.05:
            merged.append([s, e])
        else:
            merged[-1][1] = max(merged[-1][1], e)

    if cut_mode:
        target_list = [(s, e) for s, e in merged]
    else:
        target_list = []
        cursor = 0.0
        for s, e in merged:
            if s > cursor + 1e-3:
                target_list.append((cursor, s))
            cursor = max(cursor, e)
        if total_dur_sec > cursor + 1e-3:
            target_list.append((cursor, total_dur_sec))

    if not target_list:
        return [(0.0, total_dur_sec)]

    margin = 0.35
    padded: List[List[float]] = []
    for s, e in target_list:
        ps = max(0.0, s - margin)
        pe = min(total_dur_sec, e + margin)
        if not padded or ps > padded[-1][1] + 1.5:
            padded.append([ps, pe])
        else:
            padded[-1][1] = max(padded[-1][1], pe)
    return [(s, e) for s, e in padded]


# ─────────────────────────────────────────────────────────────────────────────
# Téléchargement, Cache & Chargement du Modèle BS-RoFormer
# ─────────────────────────────────────────────────────────────────────────────

def _download_with_progress(url: str, dest_path: str):
    tmp_path = dest_path + ".tmp"
    req = urllib.request.Request(url, headers={"User-Agent": "OmeRyth/1.0"})
    last_pct = 12
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            total_size = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            chunk_sz = 1024 * 512
            with open(tmp_path, "wb") as f:
                while True:
                    buf = resp.read(chunk_sz)
                    if not buf:
                        break
                    f.write(buf)
                    downloaded += len(buf)
                    if total_size > 0:
                        pct = 12 + int((downloaded / total_size) * 18)
                        if pct > last_pct:
                            last_pct = min(30, pct)
                            mb_done = downloaded / (1024 * 1024)
                            mb_tot = total_size / (1024 * 1024)
                            print_progress(last_pct, 100, f"Téléchargement BS-RoFormer ({mb_done:.0f}/{mb_tot:.0f} Mo)...")
        if os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 10_000_000:
            os.replace(tmp_path, dest_path)
        else:
            raise RuntimeError("Fichier téléchargé incomplet ou corrompu.")
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def download_or_locate_bs_roformer_ckpt(model_key: str = "viperx_1297") -> str:
    cfg = VIPERX_1297_CONFIG
    filename = cfg["ckpt_filename"]
    local_dir = os.path.join(base_dir, "whisper", "cache", "bs_roformer")
    local_ckpt = os.path.join(local_dir, filename)
    if os.path.isfile(local_ckpt) and os.path.getsize(local_ckpt) > 100_000_000:
        return local_ckpt

    # Vérifier d'abord le cache HuggingFace s'il est déjà présent hors-ligne
    try:
        from huggingface_hub import hf_hub_download
        cached = hf_hub_download(repo_id=cfg["hf_repo"], filename=filename, local_files_only=True)
        if cached and os.path.isfile(cached):
            return cached
    except Exception:
        pass

    os.makedirs(local_dir, exist_ok=True)
    print_progress(12, 100, "Téléchargement unique du modèle BS-RoFormer (~639 Mo)...")
    last_err = None
    for url in cfg["urls"]:
        try:
            _download_with_progress(url, local_ckpt)
            if os.path.isfile(local_ckpt):
                return local_ckpt
        except Exception as e:
            last_err = e
            print_info(f"Miroir BS-RoFormer indisponible ({e}), essai suivant...")
    raise RuntimeError(f"Impossible de télécharger le checkpoint BS-RoFormer : {last_err}")


def load_bs_roformer_model(model_key: str = "viperx_1297", device_str: str = "auto") -> dict:
    cfg = VIPERX_1297_CONFIG
    ckpt_path = download_or_locate_bs_roformer_ckpt(model_key)

    if device_str == "auto":
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    else:
        device = torch.device(device_str)

    print_progress(31, 100, "Initialisation de l'architecture BS-RoFormer...")
    model = BSRoformer(**cfg["model"])
    raw_ckpt = torch.load(ckpt_path, map_location="cpu", weights_only=False)
    if isinstance(raw_ckpt, dict):
        if "state_dict" in raw_ckpt and isinstance(raw_ckpt["state_dict"], dict):
            state_dict = raw_ckpt["state_dict"]
        elif "state" in raw_ckpt and isinstance(raw_ckpt["state"], dict):
            state_dict = raw_ckpt["state"]
        elif "model" in raw_ckpt and isinstance(raw_ckpt["model"], dict):
            state_dict = raw_ckpt["model"]
        else:
            state_dict = raw_ckpt
    else:
        raise RuntimeError("Format de checkpoint BS-RoFormer non reconnu.")

    cleaned_sd = {}
    for k, v in state_dict.items():
        nk = k[7:] if k.startswith("module.") else k
        cleaned_sd[nk] = v

    incompatible = model.load_state_dict(cleaned_sd, strict=False)
    real_missing = [k for k in incompatible.missing_keys if "rotary_embed" not in k]
    real_unexpected = [k for k in incompatible.unexpected_keys if "rotary_embed" not in k]
    if real_missing or real_unexpected:
        raise RuntimeError(
            f"Incompatibilité poids BS-RoFormer : manquants={real_missing[:5]}, inattendus={real_unexpected[:5]}"
        )

    model.eval()
    model = model.to(device)

    return {
        "model": model,
        "device": device,
        "sample_rate": cfg["sample_rate"],
        "chunk_size": cfg["chunk_size"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Inférence Overlap-Add (Fenêtrage Trapézoïdal)
# ─────────────────────────────────────────────────────────────────────────────

def windowing_array(window_size: int, fade_size: int) -> torch.Tensor:
    """Fenêtre trapézoïdale symétrique pour un raccord sans clic entre segments."""
    if window_size <= 0:
        return torch.ones(0, dtype=torch.float32)
    if fade_size <= 0 or 2 * fade_size >= window_size:
        return torch.ones(window_size, dtype=torch.float32)
    fadein = torch.linspace(0.0, 1.0, fade_size, dtype=torch.float32)
    fadeout = torch.linspace(1.0, 0.0, fade_size, dtype=torch.float32)
    window = torch.ones(window_size, dtype=torch.float32)
    window[:fade_size] = fadein
    window[-fade_size:] = fadeout
    return window


def separate_bs_roformer(
    bundle: dict,
    audio_tensor: Tensor,
    stem: str = "no_vocals",
    num_overlap: int = 2,
    target_intervals: Optional[List[Tuple[float, float]]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> Tensor:
    """
    Sépare l'audio [2, samples] à 44.1 kHz via BS-RoFormer par tuilage overlap-add.
    - `stem == "vocals"` : retourne uniquement les voix isolées.
    - `stem == "no_vocals"` : retourne `original - vocals` (fidélité 100% sur musique/bruitages).
    """
    model = bundle["model"]
    device: torch.device = bundle["device"]
    sr: int = int(bundle.get("sample_rate", 44100))
    chunk_size: int = int(bundle.get("chunk_size", 352800))

    if audio_tensor.dim() == 1:
        audio_tensor = audio_tensor.unsqueeze(0)
    if audio_tensor.shape[0] == 1:
        audio_tensor = audio_tensor.repeat(2, 1)
    elif audio_tensor.shape[0] > 2:
        audio_tensor = audio_tensor[:2]

    audio_tensor = audio_tensor.float().cpu()
    num_samples = audio_tensor.shape[-1]
    total_dur_sec = num_samples / float(sr)

    if target_intervals:
        covered_sec = sum(max(0.0, e - s) for s, e in target_intervals)
        if 0.0 < covered_sec < 0.85 * total_dur_sec:
            out_full = audio_tensor.clone() if stem == "no_vocals" else torch.zeros_like(audio_tensor)
            total_slices = len(target_intervals)
            fade_samp = min(int(0.03 * sr), 1323)
            for idx_slice, (s_sec, e_sec) in enumerate(target_intervals):
                s_idx = max(0, min(num_samples, int(round(s_sec * sr))))
                e_idx = max(s_idx, min(num_samples, int(round(e_sec * sr))))
                if e_idx - s_idx < 64:
                    continue
                sub_audio = audio_tensor[:, s_idx:e_idx]

                def sub_progress(pct: int, msg: str):
                    if progress_cb is not None:
                        base_p = 35 + int(((idx_slice + (pct - 35) / 59.0) / total_slices) * 59)
                        progress_cb(min(94, max(35, base_p)), msg)

                sub_out = separate_bs_roformer(
                    bundle,
                    sub_audio,
                    stem=stem,
                    num_overlap=num_overlap,
                    target_intervals=None,
                    progress_cb=sub_progress,
                )
                sub_len = e_idx - s_idx
                sub_out = sub_out[:, :sub_len]
                # Fondu enchaîné doux aux raccords avec la piste hors-zone
                if fade_samp > 4 and sub_len > 2 * fade_samp:
                    alpha = torch.ones(sub_len, dtype=torch.float32)
                    alpha[:fade_samp] = torch.linspace(0.0, 1.0, fade_samp)
                    alpha[-fade_samp:] = torch.linspace(1.0, 0.0, fade_samp)
                    out_full[:, s_idx:e_idx] = (
                        out_full[:, s_idx:e_idx] * (1.0 - alpha) + sub_out * alpha
                    )
                else:
                    out_full[:, s_idx:e_idx] = sub_out
            return out_full

    num_overlap = max(1, int(num_overlap))
    step = max(1, chunk_size // num_overlap)
    fade_size = max(1, chunk_size // 10)
    border = max(0, chunk_size - step)

    if num_samples > 2 * border and border > 0:
        padded = F.pad(audio_tensor, (border, border), mode="reflect")
    elif border > 0:
        padded = F.pad(audio_tensor, (border, border), mode="constant", value=0.0)
    else:
        padded = audio_tensor

    padded_len = padded.shape[-1]
    window = windowing_array(chunk_size, fade_size)

    starts = list(range(0, max(1, padded_len - chunk_size + 1), step))
    if not starts or (starts[-1] + chunk_size < padded_len):
        starts.append(max(0, padded_len - chunk_size))
    if padded_len < chunk_size:
        padded = F.pad(padded, (0, chunk_size - padded_len), mode="constant", value=0.0)
        padded_len = chunk_size
        starts = [0]

    result_acc = torch.zeros((2, padded_len), dtype=torch.float32)
    counter = torch.zeros((1, padded_len), dtype=torch.float32)
    use_autocast = device.type == "cuda"

    total_chunks = max(1, len(starts))
    with torch.inference_mode():
        for ci, i in enumerate(starts):
            part = padded[:, i : i + chunk_size]
            if float(part.abs().max()) < 1e-5:
                # Silence pur : pas besoin de lancer le Transformer
                w_local = window.clone()
                if i == 0:
                    w_local[:fade_size] = 1.0
                if i + chunk_size >= padded_len:
                    w_local[-fade_size:] = 1.0
                counter[:, i : i + chunk_size] += w_local
            else:
                inp = part.unsqueeze(0).to(device)
                with torch.amp.autocast("cuda", dtype=torch.float16, enabled=use_autocast):
                    out = model(inp)
                # out: [1, num_stems, 2, chunk_size] -> stem 0 = vocals
                est_vocals = out[0, 0].float().cpu()
                w_local = window.clone()
                if i == 0:
                    w_local[:fade_size] = 1.0
                if i + chunk_size >= padded_len:
                    w_local[-fade_size:] = 1.0
                result_acc[:, i : i + chunk_size] += est_vocals * w_local
                counter[:, i : i + chunk_size] += w_local

            if progress_cb is not None:
                pct = 35 + int(((ci + 1) / total_chunks) * 59)
                progress_cb(min(94, pct), f"Séparation BS-RoFormer en cours ({ci + 1}/{total_chunks})...")

    vocals = result_acc / counter.clamp(min=1e-6)
    if border > 0:
        vocals = vocals[:, border : border + num_samples]
    else:
        vocals = vocals[:, :num_samples]

    if stem == "vocals":
        return vocals
    return audio_tensor - vocals


def main():
    parser = argparse.ArgumentParser(description="OmeRyth — Séparation Vocale IA par BS-RoFormer")
    parser.add_argument("--input", required=True, help="Chemin d'accès au fichier vidéo ou audio source")
    parser.add_argument("--output", required=True, help="Chemin où enregistrer le fichier audio séparé (WAV)")
    parser.add_argument("--stem", default="no_vocals", choices=["no_vocals", "vocals"],
                        help="Piste souhaitée : 'no_vocals' (instrumental/bruitages) ou 'vocals' (voix isolées)")
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"],
                        help="Périphérique de calcul : 'auto', 'cuda' ou 'cpu'")
    parser.add_argument("--model", default="viperx_1297",
                        help="Variante du modèle BS-RoFormer (défaut : 'viperx_1297')")
    parser.add_argument("--overlap", type=int, default=2,
                        help="Facteur de recouvrement (2 = rapide/studio, 4 = ultra-propre)")
    parser.add_argument("--threads", type=int, default=0,
                        help="Nombre de threads CPU (0 = tous les cœurs disponibles)")
    parser.add_argument("--zones", default="",
                        help="Intervalles temporels ciblés 'start1-end1,start2-end2'")
    parser.add_argument("--cut-mode", default="true", choices=["true", "false"],
                        help="Mode des balises : 'true' (couper la voix dans les zones) ou 'false' (garder dans les zones)")
    parser.add_argument("--dry-run", action="store_true", help="Mode vérification CLI sans inférence")
    args = parser.parse_args()

    input_file = os.path.abspath(args.input)
    output_file = os.path.abspath(args.output)

    if not os.path.exists(input_file):
        print_error(f"Fichier source introuvable : {input_file}")
        sys.exit(1)

    if args.dry_run:
        print_info("Dry-run BS-RoFormer validé avec succès.")
        print(f"SUCCESS:{output_file}", flush=True)
        sys.exit(0)

    print_progress(5, 100, "Initialisation de BS-RoFormer (lucidrains)...")

    try:
        import soundfile as sf
    except ImportError as e_imp:
        print_error(f"Dépendance Python manquante ({e_imp}).")
        sys.exit(1)

    total_sys_cores = os.cpu_count() or 8
    num_threads = args.threads if (args.threads and args.threads > 0) else total_sys_cores
    try:
        torch.set_num_threads(num_threads)
    except Exception:
        pass

    temp_audio_path = None
    is_temp = False
    try:
        print_progress(8, 100, "Extraction du flux audio 44.1 kHz stéréo...")
        temp_audio_path, is_temp = extract_audio_44k_stereo(input_file)

        wav_np, sr = sf.read(temp_audio_path, dtype="float32", always_2d=True)
        audio_tensor = torch.from_numpy(wav_np.T.copy())
        total_dur_sec = audio_tensor.shape[-1] / float(sr)

        target_intervals = None
        if args.zones and args.zones.strip():
            is_cut = args.cut_mode.lower() != "false"
            target_intervals = parse_target_intervals(args.zones, total_dur_sec, cut_mode=is_cut)

        bundle = load_bs_roformer_model(model_key=args.model, device_str=args.device)
        dev_label = "GPU NVIDIA (CUDA FP16)" if bundle["device"].type == "cuda" else f"CPU ({num_threads} threads)"
        print_info(f"BS-RoFormer chargé sur {dev_label}")

        print_progress(35, 100, "Séparation vocale haute fidélité BS-RoFormer...")
        out_waveform = separate_bs_roformer(
            bundle,
            audio_tensor,
            stem=args.stem,
            num_overlap=max(1, args.overlap),
            target_intervals=target_intervals,
            progress_cb=lambda pct, msg: print_progress(pct, 100, msg),
        )

        print_progress(96, 100, "Sauvegarde du master audio final...")
        out_dir = os.path.dirname(output_file)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        out_np = out_waveform.cpu().numpy().T.clip(-1.0, 1.0)
        sf.write(output_file, out_np, bundle["sample_rate"], subtype="PCM_16")

        print_progress(100, 100, "Séparation BS-RoFormer terminée avec succès !")
        print(f"SUCCESS:{output_file}", flush=True)

    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print_error(f"Erreur durant l'exécution de BS-RoFormer : {e}")
        sys.exit(1)
    finally:
        if is_temp and temp_audio_path and os.path.exists(temp_audio_path):
            try:
                os.remove(temp_audio_path)
            except Exception:
                pass


if __name__ == "__main__":
    main()
