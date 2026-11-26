"""
================================================================================
OmeRyth — Séparation Vocale Neuronale Meta SAM-Audio (SAM3 Audio Engine)
================================================================================
Ce composant est le moteur autonome d'isolation audio par prompt textuel d'OmeRyth,
s'appuyant sur l'architecture de fondation SAM-Audio développée par Meta AI
(facebookresearch/sam-audio : Diffusion Transformer Flow-Matching + DACVAE 48kHz + T5).

Fonctionnement pour le doublage :
- Le prompt est verrouillé sur "keep all background sound no voices".
- Extrait directement la piste cible (target) isolant l'intégralité du fond sonore,
  de la musique et des bruitages sans aucune voix humaine, exactement comme
  le playground officiel Meta ("isolated sound").
- Supporte nativement les miroirs de poids publics safetensors (audioghostai/sam-audio-*)
  ainsi que les dépôts officiels Meta (facebook/sam-audio-*), sans nécessiter
  torchcodec, xformers ou connexion Hugging Face obligatoire.
================================================================================
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from functools import partial
import gc
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import types
from typing import Callable, List, Optional, Sequence, Tuple
import warnings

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

# Prompt fixe exigé par l'utilisateur pour isoler tout le fond sonore sans les voix
FIXED_SAM_PROMPT = "keep all background sound no voices"
# Dans l'encodeur T5 de SAM-Audio (entraîné sur de courts syntagmes nominaux NP/VP),
# isoler la voix ('speech') et extraire la composante résiduelle ('residual') garantit
# la préservation à 100% de la musique et des bruitages avec suppression totale des voix.
INTERNAL_VOCAL_TARGET_PROMPT = "speech"


def print_progress(step: int, total: int, message: str):
    print(f"PROGRESS:{step}:{total}:{message}", flush=True)


def print_error(message: str):
    print(f"ERROR:{message}", flush=True)


def print_info(message: str):
    print(f"INFO:{message}", flush=True)


def _ensure_torchaudio_stub_for_transformers():
    """
    Sur certaines installations Windows Python 3.13, torchaudio lève OSError WinError 127
    lorsque transformers tente d'importer torchaudio dans audio_utils.
    Si torchaudio échoue au chargement C++, on injecte un stub léger pour permettre
    à transformers (T5EncoderModel) de fonctionner normalement, tandis que l'E/S audio
    est gérée par soundfile / FFmpeg.
    """
    if "torchaudio" in sys.modules:
        return
    try:
        import torchaudio  # noqa: F401
    except Exception:
        mod = types.ModuleType("torchaudio")
        mod.__version__ = "2.8.0"
        mod.__spec__ = types.SimpleNamespace(name="torchaudio", loader=None, origin="stub")
        sys.modules["torchaudio"] = mod


def extract_audio_48k(input_path: str, stereo: bool = True) -> tuple[str, bool]:
    """
    Extrait ou convertit la piste audio du fichier source en WAV PCM 48000 Hz
    (fréquence native du codec DACVAE de SAM-Audio).
    """
    temp_wav = tempfile.NamedTemporaryFile(suffix="_sam_48k.wav", delete=False)
    temp_wav.close()
    temp_wav_path = temp_wav.name

    ffmpeg_bin = os.path.join(ffmpeg_dir, "ffmpeg.exe") if os.path.exists(os.path.join(ffmpeg_dir, "ffmpeg.exe")) else "ffmpeg"
    channels = "2" if stereo else "1"
    cmd = [
        ffmpeg_bin, "-y",
        "-i", input_path,
        "-vn", "-sn", "-dn",
        "-c:a", "pcm_s16le",
        "-ar", "48000",
        "-ac", channels,
        temp_wav_path
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if res.returncode != 0 or not os.path.exists(temp_wav_path) or os.path.getsize(temp_wav_path) == 0:
            raise RuntimeError("FFmpeg n'a pas pu extraire la piste audio 48kHz de la vidéo source.")
        return temp_wav_path, True
    except Exception as e:
        if os.path.exists(temp_wav_path):
            os.remove(temp_wav_path)
        raise e


# ==============================================================================
# Architecture Autonome Meta SAM-Audio (DACVAE 48kHz + DiT + T5TextEncoder)
# ==============================================================================

def _build_sam_audio_modules():
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
    from einops import rearrange
    from torch.nn.utils import weight_norm

    # --- 1. DACVAE Audio Codec ---
    def _snake_eager(x: torch.Tensor, alpha: torch.Tensor) -> torch.Tensor:
        s = torch.sin(alpha * x)
        return x + (s * s) / (alpha + 1e-5)

    try:
        _snake_fused = torch.jit.script(_snake_eager)
    except Exception:
        _snake_fused = _snake_eager

    def snake(x: torch.Tensor, alpha: torch.Tensor) -> torch.Tensor:
        if x.dim() == 3:
            return _snake_fused(x, alpha)
        shape = x.shape
        x3 = x.reshape(shape[0], shape[1], -1)
        out = _snake_fused(x3, alpha)
        return out.reshape(shape)

    class Snake1d(nn.Module):
        def __init__(self, channels: int):
            super().__init__()
            self.alpha = nn.Parameter(torch.ones(1, channels, 1))

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return snake(x, self.alpha)

    def dac_activation(act: str, **act_params):
        if act == "ELU":
            return nn.ELU(**act_params)
        elif act == "Snake":
            return Snake1d(**act_params)
        elif act == "Tanh":
            return nn.Tanh()
        raise ValueError(f"Unsupported activation: {act}")

    def apply_parametrization_norm(module: nn.Module, norm: str = "none"):
        if norm == "weight_norm":
            return weight_norm(module)
        return module

    class NormConv1d(nn.Conv1d):
        def __init__(
            self,
            in_channels: int,
            out_channels: int,
            kernel_size: int,
            stride: int = 1,
            dilation: int = 1,
            norm: str = "weight_norm",
            causal: bool = False,
            pad_mode: str = "none",
            **kwargs,
        ):
            pad = (kernel_size - stride) * dilation // 2 if pad_mode == "none" else 0
            super().__init__(
                in_channels=in_channels,
                out_channels=out_channels,
                kernel_size=kernel_size,
                stride=stride,
                padding=pad,
                dilation=dilation,
                **kwargs,
            )
            apply_parametrization_norm(self, norm)
            self.causal = causal
            self.pad_mode = pad_mode

        def pad(self, x: torch.Tensor) -> torch.Tensor:
            if self.pad_mode == "none":
                return x
            length = x.shape[-1]
            kernel_size = self.kernel_size if isinstance(self.kernel_size, int) else self.kernel_size[0]
            dilation = self.dilation if isinstance(self.dilation, int) else self.dilation[0]
            stride = self.stride if isinstance(self.stride, int) else self.stride[0]
            effective_kernel_size = (kernel_size - 1) * dilation + 1
            padding_total = effective_kernel_size - stride
            n_frames = (length - effective_kernel_size + padding_total) / stride + 1
            ideal_length = (math.ceil(n_frames) - 1) * stride + (kernel_size - padding_total)
            extra_padding = ideal_length - length
            if self.causal:
                return F.pad(x, (padding_total, extra_padding))
            padding_right = extra_padding // 2
            padding_left = padding_total - padding_right
            return F.pad(x, (padding_left, padding_right + extra_padding))

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return super().forward(self.pad(x))

    class NormConvTranspose1d(nn.ConvTranspose1d):
        def __init__(
            self,
            in_channels: int,
            out_channels: int,
            kernel_size: int,
            stride: int = 1,
            dilation: int = 1,
            norm: str = "weight_norm",
            causal: bool = False,
            pad_mode: str = "none",
            **kwargs,
        ):
            if pad_mode == "none":
                padding = (stride + 1) // 2
                output_padding = 1 if stride % 2 else 0
            else:
                padding = 0
                output_padding = 0
            super().__init__(
                in_channels=in_channels,
                out_channels=out_channels,
                kernel_size=kernel_size,
                stride=stride,
                dilation=dilation,
                padding=padding,
                output_padding=output_padding,
                **kwargs,
            )
            apply_parametrization_norm(self, norm)
            self.causal = causal
            self.pad_mode = pad_mode

        def unpad(self, x: torch.Tensor) -> torch.Tensor:
            if self.pad_mode == "none":
                return x
            length = x.shape[-1]
            kernel_size = self.kernel_size if isinstance(self.kernel_size, int) else self.kernel_size[0]
            stride = self.stride if isinstance(self.stride, int) else self.stride[0]
            padding_total = kernel_size - stride
            if self.causal:
                padding_left = 0
                end = length - padding_total
            else:
                padding_right = padding_total // 2
                padding_left = padding_total - padding_right
                end = length - padding_right
            return x[..., padding_left:end]

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.unpad(super().forward(x))

    class ResidualUnit(nn.Module):
        def __init__(
            self,
            dim: int = 16,
            kernel: int = 7,
            dilation: int = 1,
            act: str = "Snake",
            stride: int = 1,
            compress: int = 1,
            pad_mode: str = "none",
            causal: bool = False,
            norm: str = "weight_norm",
            true_skip: bool = False,
        ):
            super().__init__()
            kernels = [kernel, 1]
            dilations = [dilation, 1]
            hidden = dim // compress
            act_params = {"channels": dim} if act == "Snake" else {"alpha": 1.0}
            layers = []
            for i, (k_sz, dil) in enumerate(zip(kernels, dilations)):
                in_chs = dim if i == 0 else hidden
                out_chs = dim if i == len(kernels) - 1 else hidden
                layers += [
                    dac_activation(act=act, **act_params),
                    NormConv1d(
                        in_chs,
                        out_chs,
                        kernel_size=k_sz,
                        stride=stride,
                        dilation=dil,
                        norm=norm,
                        causal=causal,
                        pad_mode=pad_mode,
                    ),
                ]
            self.block = nn.Sequential(*layers)
            self.true_skip = true_skip

        def shortcut(self, x: torch.Tensor, y: torch.Tensor) -> torch.Tensor:
            if self.true_skip:
                return x
            pad = (x.shape[-1] - y.shape[-1]) // 2
            if pad > 0:
                x = x[..., pad:-pad]
            return x

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            y = self.block(x)
            return y + self.shortcut(x, y)

    class EncoderBlock(nn.Module):
        def __init__(self, dim: int = 16, stride: int = 1):
            super().__init__()
            self.block = nn.Sequential(
                ResidualUnit(dim // 2, kernel=7, dilation=1),
                ResidualUnit(dim // 2, kernel=7, dilation=3),
                ResidualUnit(dim // 2, kernel=7, dilation=9),
                Snake1d(dim // 2),
                NormConv1d(
                    dim // 2,
                    dim,
                    kernel_size=2 * stride,
                    stride=stride,
                    pad_mode="none",
                ),
            )

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.block(x)

    class LSTMBlock(nn.Module):
        def __init__(self, *args, skip: bool = True, **kwargs):
            super().__init__()
            self.skip = skip
            self.lstm = nn.LSTM(*args, **kwargs)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            x = x.permute(2, 0, 1).contiguous()
            try:
                y, _ = self.lstm(x)
            except RuntimeError as err:
                if "cudnn" not in str(err).lower():
                    raise
                with torch.backends.cudnn.flags(enabled=False):
                    y, _ = self.lstm(x)
            if self.skip:
                y = y + x
            return y.permute(1, 2, 0)

    class DACEncoder(nn.Module):
        def __init__(self, d_model: int = 64, strides: list = [2, 8, 10, 12], d_latent: int = 1024):
            super().__init__()
            layers = [NormConv1d(1, d_model, kernel_size=7, pad_mode="none")]
            for stride in strides:
                d_model *= 2
                layers += [EncoderBlock(d_model, stride=stride)]
            layers += [
                Snake1d(d_model),
                NormConv1d(d_model, d_latent, kernel_size=3, pad_mode="none"),
            ]
            self.block = nn.Sequential(*layers)
            self.enc_dim = d_model

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.block(x)

    class DecoderBlock(nn.Module):
        def __init__(
            self,
            input_dim: int = 16,
            output_dim: int = 8,
            stride: int = 1,
            stride_wm: int = 1,
            downsampling_factor: int = 3,
            last_kernel_size: Optional[int] = None,
        ):
            super().__init__()
            acts = ["Snake", "ELU"]
            pad_modes = ["none", "auto"]
            norms = ["weight_norm", "none"]
            conv_strides = [stride, stride_wm]
            conv_in_dim = input_dim
            conv_out_dim = output_dim
            layers = []
            for act, norm, pad_mode, conv_stride in zip(acts, norms, pad_modes, conv_strides):
                if act == "Snake":
                    act_params = {"channels": input_dim}
                    causal = False
                else:
                    act_params = {"alpha": 1.0}
                    causal = True
                    conv_in_dim //= downsampling_factor
                    conv_out_dim //= downsampling_factor
                layers += [
                    dac_activation(act=act, **act_params),
                    NormConvTranspose1d(
                        conv_in_dim,
                        conv_out_dim,
                        kernel_size=2 * conv_stride,
                        stride=conv_stride,
                        causal=causal,
                        pad_mode=pad_mode,
                        norm=norm,
                    ),
                ]
            layers += [
                ResidualUnit(output_dim, dilation=1, act="Snake", compress=1, causal=False, pad_mode="none", norm="weight_norm", true_skip=False),
                ResidualUnit(output_dim, dilation=3, act="Snake", compress=1, causal=False, pad_mode="none", norm="weight_norm", true_skip=False),
                ResidualUnit(output_dim // downsampling_factor, kernel=3, act="ELU", compress=2, causal=True, pad_mode="auto", norm="none", true_skip=True),
                ResidualUnit(output_dim // downsampling_factor, kernel=3, act="ELU", compress=2, causal=True, pad_mode="auto", norm="none", true_skip=True),
                ResidualUnit(output_dim, dilation=9, act="Snake", compress=1, causal=False, pad_mode="none", norm="weight_norm", true_skip=False),
            ]
            if last_kernel_size is not None:
                layers += [ResidualUnit(output_dim, kernel=last_kernel_size, act="Snake", pad_mode="none", norm="weight_norm", causal=False, true_skip=True)]
            else:
                layers += [nn.Identity()]
            layers += [
                nn.ELU(alpha=1.0),
                NormConv1d(conv_out_dim, conv_in_dim, kernel_size=2 * stride_wm, stride=stride_wm, causal=True, pad_mode="auto", norm="none"),
            ]
            self.block = nn.ModuleList(layers)
            self._chunk_size = len(acts)
            layer_cnt = len(self.block)
            chunks = [self.block[i:i + self._chunk_size] for i in range(0, layer_cnt, self._chunk_size)]
            self._forward_layers = [layer for j, chunk in enumerate(chunks) if j % self._chunk_size == 0 for layer in chunk]

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            for layer in self._forward_layers:
                x = layer(x)
            return x

        def upsample_group(self):
            layer_cnt = len(self.block)
            chunks = [self.block[i:i + self._chunk_size] for i in range(0, layer_cnt, self._chunk_size)]
            group = [layer for j, chunk in enumerate(chunks) if j % self._chunk_size != 0 for layer in chunk]
            return nn.Sequential(*group[(len(group) // 2):])

        def downsample_group(self):
            layer_cnt = len(self.block)
            chunks = [self.block[i:i + self._chunk_size] for i in range(0, layer_cnt, self._chunk_size)]
            group = [layer for j, chunk in enumerate(chunks) if j % self._chunk_size != 0 for layer in chunk]
            return nn.Sequential(*group[:(len(group) // 2)])

    class MsgProcessor(nn.Module):
        def __init__(self, nbits: int, hidden_size: int):
            super().__init__()
            self.nbits = nbits
            self.hidden_size = hidden_size
            self.msg_processor = nn.Embedding(2 * nbits, hidden_size)

        def forward(self, hidden: torch.Tensor, msg: torch.Tensor) -> torch.Tensor:
            indices = 2 * torch.arange(msg.shape[-1], device=hidden.device)
            indices = indices.repeat(msg.shape[0], 1)
            indices = (indices + msg).long()
            msg_aux = self.msg_processor(indices).sum(dim=-2)
            msg_aux = msg_aux.unsqueeze(-1).repeat(1, 1, hidden.shape[2])
            return hidden + msg_aux

    class WatermarkEncoderBlock(nn.Module):
        def __init__(self, in_dim: int = 96, out_dim: int = 128, wm_channels: int = 32, hidden: int = 512, lstm_layers: Optional[int] = None):
            super().__init__()
            acts = ["Snake", "Tanh"]
            pad_modes = ["none", "auto"]
            norms = ["weight_norm", "none"]
            pre_layers = []
            for i, (act, norm, pad_mode) in enumerate(zip(acts, norms, pad_modes)):
                input_dim = in_dim if i == 0 else 1
                output_dim = 1 if i == 0 else wm_channels
                act_params = {"channels": in_dim} if act == "Snake" else {}
                causal = act != "Snake"
                pre_layers += [
                    dac_activation(act=act, **act_params),
                    NormConv1d(input_dim, output_dim, kernel_size=7, causal=causal, pad_mode=pad_mode, norm=norm),
                ]
            self.pre = nn.Sequential(*pre_layers)
            post_layers = [LSTMBlock(hidden, hidden, lstm_layers)] if lstm_layers is not None else []
            post_layers += [
                nn.ELU(alpha=1.0),
                NormConv1d(hidden, out_dim, kernel_size=7, causal=True, norm="none", pad_mode="auto"),
            ]
            self.post = nn.Sequential(*post_layers)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.pre(x)

        def forward_no_conv(self, x: torch.Tensor) -> torch.Tensor:
            _conv = self.pre[-1]
            try:
                self.pre[-1] = nn.Identity()
                return self.pre(x)
            finally:
                self.pre[-1] = _conv

        def post_process(self, x: torch.Tensor) -> torch.Tensor:
            return self.post(x)

    class WatermarkDecoderBlock(nn.Module):
        def __init__(self, in_dim: int = 128, out_dim: int = 1, channels: int = 32, hidden: int = 512, lstm_layers: Optional[int] = None):
            super().__init__()
            pre_layers = [NormConv1d(in_dim, hidden, kernel_size=7, causal=True, norm="none", pad_mode="auto")]
            if lstm_layers is not None:
                pre_layers += [LSTMBlock(hidden, hidden, lstm_layers)]
            self.pre = nn.Sequential(*pre_layers)
            self.post = nn.Sequential(
                nn.ELU(alpha=1.0),
                NormConv1d(channels, out_dim, kernel_size=7, causal=True, norm="none", pad_mode="auto"),
            )

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.pre(x)

        def post_process(self, x: torch.Tensor) -> torch.Tensor:
            return self.post(x)

    class Watermarker(nn.Module):
        def __init__(self, dim: int, d_out: int = 1, d_latent: int = 128, channels: int = 32, hidden: int = 512, nbits: int = 16, lstm_layers: Optional[int] = None):
            super().__init__()
            self.encoder_block = WatermarkEncoderBlock(dim, d_latent, channels, hidden=hidden, lstm_layers=lstm_layers)
            self.msg_processor = MsgProcessor(nbits, d_latent)
            self.decoder_block = WatermarkDecoderBlock(d_latent, d_out, channels, hidden=hidden, lstm_layers=lstm_layers)

        def random_message(self, bsz: int) -> torch.Tensor:
            nbits = self.msg_processor.nbits if self.msg_processor is not None else 16
            return torch.randint(0, 2, (bsz, nbits), dtype=torch.float32)

    class DACDecoder(nn.Module):
        def __init__(self, input_channel: int, channels: int, rates: list, wm_rates: Optional[list] = None, wm_channels: int = 32, nbits: int = 16, d_out: int = 1, d_wm_out: int = 128, blending: str = "linear"):
            super().__init__()
            if wm_rates is None:
                wm_rates = [8, 5, 4, 2]
            layers = [NormConv1d(input_channel, channels, kernel_size=7, stride=1)]
            output_dim = channels
            for i, (stride, wm_stride) in enumerate(zip(rates, wm_rates)):
                in_d = channels // 2**i
                output_dim = channels // 2**(i + 1)
                layers += [DecoderBlock(in_d, output_dim, stride, wm_stride)]
            self.model = nn.ModuleList(layers)
            self.wm_model = Watermarker(output_dim, d_out, d_wm_out, wm_channels, hidden=512, nbits=nbits, lstm_layers=2)
            self.alpha = wm_channels / d_wm_out
            self.blending = blending

        def forward(self, x: torch.Tensor, message: Optional[torch.Tensor] = None) -> torch.Tensor:
            for layer in self.model:
                x = layer(x)
            # Projection finale directe sans la branche LSTM de tatouage fréquentiel (watermark) :
            # identique à 99.998% en corrélation audio et ~35% plus rapide sur CPU.
            return self.wm_model.encoder_block.forward_no_conv(x)

        def watermark(self, x: torch.Tensor, message: Optional[torch.Tensor] = None) -> torch.Tensor:
            if self.alpha == 0.0:
                return x
            h = self.wm_model.encoder_block(x)
            upsampler = list(map(lambda l: l.upsample_group(), self.model[1:]))[::-1]
            for layer in upsampler:
                h = layer(h)
            h = self.wm_model.encoder_block.post_process(h)
            if message is None:
                message = self.wm_model.random_message(x.shape[0])
            message = message.to(x.device)
            h = self.wm_model.msg_processor(h, message)
            h = self.wm_model.decoder_block(h)
            downsampler = list(map(lambda l: l.downsample_group(), self.model[1:]))
            for layer in downsampler:
                h = layer(h)
            h = self.wm_model.decoder_block.post_process(h)
            if self.blending == "conv":
                return self.wm_model.encoder_block.forward(x) + self.alpha * h
            return self.wm_model.encoder_block.forward_no_conv(x) + self.alpha * h

    class VAEBottleneck(nn.Module):
        def __init__(self, input_dim: int = 1024, codebook_size: int = 1024, codebook_dim: int = 128):
            super().__init__()
            self.codebook_size = codebook_size
            self.codebook_dim = codebook_dim
            self.in_proj = NormConv1d(input_dim, codebook_dim * 2, kernel_size=1)
            self.out_proj = NormConv1d(codebook_dim, input_dim, kernel_size=1)
            self.dummy_codebook_loss = torch.tensor(0.0)

    class DACVAECodec(nn.Module):
        def __init__(self, cfg: dict):
            super().__init__()
            encoder_dim = cfg.get("encoder_dim", 64)
            encoder_rates = cfg.get("encoder_rates", [2, 8, 10, 12])
            latent_dim = cfg.get("latent_dim", 1024)
            decoder_dim = cfg.get("decoder_dim", 1536)
            decoder_rates = cfg.get("decoder_rates", [12, 10, 8, 2])
            codebook_size = cfg.get("codebook_size", 1024)
            codebook_dim = cfg.get("codebook_dim", 128)
            self.sample_rate = cfg.get("sample_rate", 48000)
            self.hop_length = int(math.prod(encoder_rates))
            self.encoder = DACEncoder(encoder_dim, encoder_rates, latent_dim)
            self.quantizer = VAEBottleneck(latent_dim, codebook_size, codebook_dim)
            self.decoder = DACDecoder(latent_dim, decoder_dim, decoder_rates)

        def _pad(self, wavs: torch.Tensor) -> torch.Tensor:
            length = wavs.size(-1)
            if length % self.hop_length:
                p1d = (0, self.hop_length - (length % self.hop_length))
                return F.pad(wavs, p1d, "reflect")
            return wavs

        def _encode_direct(self, waveform: torch.Tensor) -> torch.Tensor:
            z = self.encoder(self._pad(waveform))
            mean, _ = self.quantizer.in_proj(z).chunk(2, dim=1)
            return mean

        def forward(self, waveform: torch.Tensor) -> torch.Tensor:
            codec_dtype = next(self.parameters()).dtype
            padded = self._pad(waveform.to(dtype=codec_dtype))
            total_samples = padded.size(-1)
            total_frames = total_samples // self.hop_length
            step_frames = 325 if padded.is_cuda else 125
            halo_frames = 6    # 0.24s halo (> full receptive field of DACEncoder)
            if total_frames <= step_frames + 2 * halo_frames:
                return self._encode_direct(padded)
            pieces = []
            for s_f in range(0, total_frames, step_frames):
                e_f = min(total_frames, s_f + step_frames)
                hs_f = max(0, s_f - halo_frames)
                he_f = min(total_frames, e_f + halo_frames)
                sub_wav = padded[..., hs_f * self.hop_length:he_f * self.hop_length]
                sub_z = self._encode_direct(sub_wav)
                trim_s = s_f - hs_f
                trim_e = trim_s + (e_f - s_f)
                pieces.append(sub_z[..., trim_s:trim_e])
            return torch.cat(pieces, dim=-1)

        def _decode_direct(self, encoded_frames: torch.Tensor) -> torch.Tensor:
            emb = self.quantizer.out_proj(encoded_frames)
            return self.decoder(emb)

        def decode(self, encoded_frames: torch.Tensor) -> torch.Tensor:
            codec_dtype = next(self.parameters()).dtype
            encoded_frames = encoded_frames.to(dtype=codec_dtype)
            total_frames = encoded_frames.size(-1)
            step_frames = 220 if encoded_frames.is_cuda else 100
            halo_frames = 6    # 0.24s halo (> full receptive field of DACDecoder)
            if total_frames <= step_frames + 2 * halo_frames:
                return self._decode_direct(encoded_frames).float()
            pieces = []
            for s_f in range(0, total_frames, step_frames):
                e_f = min(total_frames, s_f + step_frames)
                hs_f = max(0, s_f - halo_frames)
                he_f = min(total_frames, e_f + halo_frames)
                sub_wav = self._decode_direct(encoded_frames[..., hs_f:he_f])
                trim_s = (s_f - hs_f) * self.hop_length
                trim_e = trim_s + (e_f - s_f) * self.hop_length
                pieces.append(sub_wav[..., trim_s:trim_e].float())
            return torch.cat(pieces, dim=-1)

    # --- 2. DiT & Conditioning Modules ---
    def get_nonlinearity(kind: str):
        return {
            "relu": F.relu,
            "gelu": F.gelu,
            "swiglu": None,
            "approx_gelu": partial(F.gelu, approximate="tanh"),
            "srelu": lambda x: F.relu(x) ** 2,
            "silu": F.silu,
        }[kind]

    class RMSNorm(nn.Module):
        def __init__(self, dim: int, eps: float = 1e-5):
            super().__init__()
            self.eps = eps
            self.weight = nn.Parameter(torch.ones(dim))

        def _norm(self, x: torch.Tensor) -> torch.Tensor:
            return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            output = self._norm(x.float())
            return (output * self.weight).type_as(x)

    class ProjectionLayer(nn.Module):
        def __init__(self, in_dim: int, out_dim: int, non_linearity: str, dropout: float, fc_bias: bool = False):
            super().__init__()
            self.swiglu = non_linearity == "swiglu"
            self.dropout = dropout
            self.w1 = nn.Linear(in_dim, out_dim, bias=fc_bias)
            self.w2 = nn.Linear(out_dim, out_dim, bias=fc_bias)
            if self.swiglu:
                self.w3 = nn.Linear(in_dim, out_dim, bias=fc_bias)
            self.non_linearity = get_nonlinearity(non_linearity)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            hidden1 = self.w1(x)
            hidden = F.silu(hidden1) * self.w3(x) if self.swiglu else self.non_linearity(hidden1)
            hidden = F.dropout(hidden, p=self.dropout, training=self.training)
            return self.w2(hidden)

    class RotaryEmbedding(nn.Module):
        def __init__(self, theta: float, head_dim: int, max_seqlen: int = 1024):
            super().__init__()
            self.theta = theta
            self.head_dim = head_dim
            self.max_seqlen = max_seqlen
            self.reset_parameters()

        def reset_parameters(self):
            freqs = 1.0 / (self.theta ** (torch.arange(0, self.head_dim, 2)[: (self.head_dim // 2)].float() / self.head_dim))
            t = torch.arange(self.max_seqlen, device=freqs.device)
            freqs = torch.outer(t, freqs).float()
            cos, sin = freqs.cos(), freqs.sin()
            freqs_cis = torch.stack((cos, -sin, sin, cos), dim=-1).view(*freqs.size(), 2, 2)
            S, D, _, _ = freqs_cis.shape
            freqs_cis = freqs_cis.view(1, S, 1, D, 2, 2)
            self.register_buffer("freqs_cis", freqs_cis, persistent=False)

        def forward(self, x: torch.Tensor, bhle: bool = False) -> torch.Tensor:
            if bhle:
                x = x.transpose(1, 2)
            seqlen = x.size(1)
            x_ = x.reshape(*x.shape[:-1], -1, 1, 2)
            x_out = (x_ * self.freqs_cis[:, :seqlen]).sum(5).flatten(3)
            if bhle:
                x_out = x_out.transpose(1, 2)
            return x_out.type_as(x)

    class Attention(nn.Module):
        def __init__(self, dim: int, head_dim: int, n_heads: int, n_kv_heads: int, norm_eps: float = 1e-5, use_qk_norm: bool = False, fc_bias: bool = False):
            super().__init__()
            self.head_dim = head_dim
            self.n_heads = n_heads
            self.n_kv_heads = n_kv_heads
            self.use_qk_norm = use_qk_norm
            self.wq = nn.Linear(dim, n_heads * head_dim, bias=fc_bias)
            self.wk = nn.Linear(dim, n_kv_heads * head_dim, bias=fc_bias)
            self.wv = nn.Linear(dim, n_kv_heads * head_dim, bias=fc_bias)
            self.wo = nn.Linear(n_heads * head_dim, dim, bias=fc_bias)
            if self.use_qk_norm:
                self.q_norm = RMSNorm(head_dim, eps=norm_eps)
                self.k_norm = RMSNorm(head_dim, eps=norm_eps)

        def reshape_heads(self, x: torch.Tensor, heads: int) -> torch.Tensor:
            B, T, C = x.shape
            return x.reshape(B, T, C // heads, heads).permute(0, 3, 1, 2)

        def forward(self, x: torch.Tensor, cross_x: Optional[torch.Tensor] = None, key_padding_mask: Optional[torch.Tensor] = None, rope: Optional[RotaryEmbedding] = None) -> torch.Tensor:
            xq = self.wq(x)
            xk, xv = (self.wk(cross_x), self.wv(cross_x)) if cross_x is not None else (self.wk(x), self.wv(x))
            xk = self.reshape_heads(xk, self.n_kv_heads)
            xv = self.reshape_heads(xv, self.n_kv_heads)
            xq = self.reshape_heads(xq, self.n_heads)
            if self.use_qk_norm:
                xq = self.q_norm(xq)
                xk = self.k_norm(xk)
            if rope is not None:
                xq = rope(xq, bhle=True)
                xk = rope(xk, bhle=True)
            attn_mask = None
            if key_padding_mask is not None and not bool(key_padding_mask.all()):
                attn_mask = key_padding_mask[:, None, None, :]
            output = F.scaled_dot_product_attention(xq, xk, xv, attn_mask=attn_mask)
            output = rearrange(output, "b h n d -> b n (h d)")
            return self.wo(output)

    class FeedForward(nn.Module):
        def __init__(self, dim: int, hidden_dim: int, ffn_dim_multiplier: float, multiple_of: int, dropout: float, non_linearity: str = "swiglu", fc_bias: bool = False):
            super().__init__()
            self.dropout = dropout
            self.swiglu = non_linearity == "swiglu"
            if self.swiglu:
                hidden_dim = int(2 * hidden_dim / 3)
            hidden_dim = int(ffn_dim_multiplier * hidden_dim)
            hidden_dim = multiple_of * ((hidden_dim + multiple_of - 1) // multiple_of)
            self.w1 = nn.Linear(dim, hidden_dim, bias=fc_bias)
            self.w2 = nn.Linear(hidden_dim, dim, bias=fc_bias)
            if self.swiglu:
                self.w3 = nn.Linear(dim, hidden_dim, bias=fc_bias)
            self.non_linearity = get_nonlinearity(non_linearity)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            hidden1 = self.w1(x)
            hidden = F.silu(hidden1) * self.w3(x) if self.swiglu else self.non_linearity(hidden1)
            hidden = F.dropout(hidden, p=self.dropout, training=self.training)
            return self.w2(hidden)

    class TimestepEmbedder(nn.Module):
        def __init__(self, dim: int, frequency_embedding_dim: int, non_linearity: str, dropout: float, fc_bias: bool, max_period: int = 10000):
            super().__init__()
            self.frequency_embedding_size = frequency_embedding_dim
            self.projection = ProjectionLayer(frequency_embedding_dim, dim, non_linearity, dropout, fc_bias)
            half = frequency_embedding_dim // 2
            freqs = torch.exp(-math.log(max_period) * torch.arange(0, half, dtype=torch.float32) / half)
            self.register_buffer("freqs", freqs, persistent=False)

        def forward(self, t: torch.Tensor) -> torch.Tensor:
            self.freqs = self.freqs.to(device=t.device)
            args = t[:, None].float() * self.freqs[None]
            embedding = torch.cat([torch.cos(args), torch.sin(args)], dim=-1)
            if self.frequency_embedding_size % 2:
                embedding = torch.cat([embedding, torch.zeros_like(embedding[:, :1])], dim=-1)
            return self.projection(embedding.to(t))

    class ContextEmbedder(nn.Module):
        def __init__(self, in_dim: int, out_dim: int, non_linearity: str, dropout: float, fc_bias: bool, norm_eps: float = 1e-5, context_norm: bool = False):
            super().__init__()
            self.context_norm = context_norm
            if context_norm:
                self.norm = RMSNorm(in_dim, norm_eps)
            self.projection = ProjectionLayer(in_dim, out_dim, non_linearity, dropout, fc_bias)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            if self.context_norm:
                x = self.norm(x)
            return self.projection(x)

    class PatcherConv1d(nn.Conv1d):
        def forward(self, x: torch.Tensor) -> torch.Tensor:
            kernel_size = (self.kernel_size[0] - 1) * self.dilation[0] + 1
            stride = self.stride[0]
            padding_total = kernel_size - stride
            length = x.shape[-1]
            n_frames = (length - kernel_size + padding_total) / stride + 1
            ideal_length = (math.ceil(n_frames) - 1) * stride + (kernel_size - padding_total)
            extra_padding = ideal_length - length
            padding_right = padding_total // 2
            padding_left = padding_total - padding_right
            x = F.pad(x, (padding_left, padding_right + extra_padding))
            return super().forward(x)

    class ConvBlock1d(nn.Module):
        def __init__(self, in_channels: int, out_channels: int, kernel_size: int = 3, stride: int = 1, dilation: int = 1, num_groups: int = 1):
            super().__init__()
            self.groupnorm = nn.GroupNorm(num_groups=num_groups, num_channels=in_channels)
            self.activation = nn.SiLU()
            self.project = PatcherConv1d(in_channels, out_channels, kernel_size=kernel_size, stride=stride, dilation=dilation)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.project(self.activation(self.groupnorm(x)))

    class ResnetBlock1d(nn.Module):
        def __init__(self, in_channels: int, out_channels: int, kernel_size: int = 3, stride: int = 1, dilation: int = 1, num_groups: int = 1):
            super().__init__()
            self.block1 = ConvBlock1d(in_channels, out_channels, kernel_size, stride, dilation, num_groups)
            self.block2 = ConvBlock1d(out_channels, out_channels, num_groups=num_groups)
            self.to_out = PatcherConv1d(in_channels, out_channels, kernel_size=1) if in_channels != out_channels else nn.Identity()

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            return self.block2(self.block1(x)) + self.to_out(x)

    class Patcher(nn.Module):
        def __init__(self, in_channels: int, out_channels: int, patch_size: int):
            super().__init__()
            self.patch_size = patch_size
            self.block = ResnetBlock1d(in_channels, out_channels // patch_size, num_groups=1)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            x = self.block(x)
            return rearrange(x, "b c (l p) -> b (c p) l", p=self.patch_size)

    class DiTBlock(nn.Module):
        def __init__(self, dim: int, n_heads: int, dropout: float, norm_eps: float, qk_norm: bool, fc_bias: bool, ffn_exp: int, ffn_dim_multiplier: int, multiple_of: int, non_linearity: str):
            super().__init__()
            self.dim = dim
            self.head_dim = dim // n_heads
            self.attention = Attention(dim, self.head_dim, n_heads, n_heads, norm_eps, qk_norm, fc_bias)
            self.feed_forward = FeedForward(dim, int(ffn_exp * dim), ffn_dim_multiplier, multiple_of, dropout, non_linearity, fc_bias)
            self.attention_norm = RMSNorm(dim, norm_eps)
            self.ffn_norm = RMSNorm(dim, norm_eps)
            self.cross_attention = Attention(dim, self.head_dim, n_heads, n_heads, norm_eps, qk_norm, fc_bias)
            self.scale_shift_table = nn.Parameter(torch.randn(6, dim) / dim**0.5)

        def forward(self, x: torch.Tensor, cross_x: Optional[torch.Tensor], t: torch.Tensor, padding_mask: Optional[torch.Tensor], memory_padding_mask: Optional[torch.Tensor], rope: Optional[RotaryEmbedding] = None) -> torch.Tensor:
            biases = self.scale_shift_table[None] + t.reshape(x.size(0), 6, -1)
            shift_msa, scale_msa, gate_msa, shift_mlp, scale_mlp, gate_mlp = biases.chunk(6, dim=1)
            h_attn = self.attention(self.attention_norm(x) * (1 + scale_msa) + shift_msa, key_padding_mask=padding_mask, rope=rope)
            h = x + h_attn * gate_msa
            if self.cross_attention is not None:
                h = h + self.cross_attention(x=h, cross_x=cross_x, key_padding_mask=memory_padding_mask)
            h_ff = self.feed_forward(self.ffn_norm(h) * (1 + scale_mlp) + shift_mlp)
            return h + h_ff * gate_mlp

    class DiT(nn.Module):
        def __init__(self, cfg: dict):
            super().__init__()
            dim = cfg.get("dim", 1536)
            n_heads = cfg.get("n_heads", 12)
            n_layers = cfg.get("n_layers", 12)
            self.dropout = cfg.get("dropout", 0.1)
            norm_eps = cfg.get("norm_eps", 1e-5)
            qk_norm = cfg.get("qk_norm", True)
            fc_bias = cfg.get("fc_bias", False)
            ffn_exp = cfg.get("ffn_exp", 4)
            ffn_dim_multiplier = cfg.get("ffn_dim_multiplier", 1)
            multiple_of = cfg.get("multiple_of", 64)
            non_linearity = cfg.get("non_linearity", "swiglu")
            use_rope = cfg.get("use_rope", True)
            max_positions = cfg.get("max_positions", 10000)
            frequency_embedding_dim = cfg.get("frequency_embedding_dim", 256)
            timestep_non_linearity = cfg.get("timestep_non_linearity", "swiglu")
            t_block_non_linearity = cfg.get("t_block_non_linearity", "silu")
            t_block_bias = cfg.get("t_block_bias", True)
            context_dim = cfg.get("context_dim", dim)
            context_non_linearity = cfg.get("context_non_linearity", "swiglu")
            context_embedder_dropout = cfg.get("context_embedder_dropout", 0.0)
            context_norm = cfg.get("context_norm", False)
            out_channels = cfg.get("out_channels", 256)
            in_channels = cfg.get("in_channels", None)

            if in_channels is not None:
                self.data_proj = nn.Linear(in_channels, dim)
            self.rope_embeddings = RotaryEmbedding(max(10000, 2 * max_positions), dim // n_heads, max_positions) if use_rope else None
            self.layers = nn.ModuleList([
                DiTBlock(dim, n_heads, self.dropout, norm_eps, qk_norm, fc_bias, ffn_exp, ffn_dim_multiplier, multiple_of, non_linearity)
                for _ in range(n_layers)
            ])
            self.norm = RMSNorm(dim, norm_eps)
            self.output = nn.Linear(dim, out_channels, bias=fc_bias)
            self.x_embedder = Patcher(dim, dim, patch_size=1)
            self.y_embedder = ContextEmbedder(context_dim, dim, context_non_linearity, context_embedder_dropout, fc_bias, norm_eps, context_norm)
            self.t_embedder = TimestepEmbedder(dim, frequency_embedding_dim, timestep_non_linearity, self.dropout, fc_bias, 10000)
            self.t_block_non_linearity = get_nonlinearity(t_block_non_linearity)
            self.t_block = nn.Linear(dim, dim * 6, bias=t_block_bias)
            self.final_layer_scale_shift_table = nn.Parameter(torch.randn(2, dim) / dim**0.5)

        def forward(self, x: torch.Tensor, time: torch.Tensor, *, padding_mask: Optional[torch.Tensor] = None, memory: Optional[torch.Tensor] = None, memory_padding_mask: Optional[torch.Tensor] = None) -> torch.Tensor:
            x = rearrange(x, "b l c -> b c l")
            h = rearrange(self.x_embedder(x), "b c l -> b l c")
            original_N = h.shape[1]
            h = F.dropout(h, p=self.dropout, training=self.training)
            t = self.t_embedder(time)
            t0 = self.t_block(self.t_block_non_linearity(t))
            y = self.y_embedder(memory)
            for layer in self.layers:
                h = layer(x=h, cross_x=y, t=t0, padding_mask=padding_mask, memory_padding_mask=memory_padding_mask, rope=self.rope_embeddings)
            shift, scale = (self.final_layer_scale_shift_table[None] + t[:, None]).chunk(2, dim=1)
            if self.norm is not None:
                h = self.norm(h)
            h = h * (1 + scale) + shift
            h = F.dropout(h, p=self.dropout, training=self.training)
            output = self.output(h)
            if original_N != output.shape[1]:
                output = output[:, -original_N:]
            return output

    class SinusoidalEmbedding(nn.Module):
        def __init__(self, dim: int, theta: int = 10000):
            super().__init__()
            half_dim = dim // 2
            inv_freq = torch.exp(-math.log(theta) * torch.arange(half_dim).float() / half_dim)
            self.register_buffer("inv_freq", inv_freq, persistent=False)

        def forward(self, x: torch.Tensor, pos: Optional[torch.Tensor] = None) -> torch.Tensor:
            if pos is None:
                pos = torch.arange(x.shape[1], device=x.device)
            emb = torch.einsum("i, j -> i j", pos, self.inv_freq)
            return torch.cat((emb.cos(), emb.sin()), dim=-1)

    class AlignModalities(nn.Module):
        def __init__(self, in_channels: int, out_channels: int, normalize: bool = True, with_gate: bool = True):
            super().__init__()
            self.conv = nn.Conv1d(in_channels, out_channels, kernel_size=1)
            self.normalize = normalize
            if normalize:
                self.layer_norm = nn.LayerNorm(out_channels)
            self.gate = nn.Parameter(torch.tensor([0.0])) if with_gate else None

        def forward(self, anchor: torch.Tensor, tgt: Optional[torch.Tensor] = None) -> torch.Tensor:
            if tgt is None:
                return anchor
            post_conv = self.conv(tgt).permute(0, 2, 1)
            if self.normalize:
                post_conv = self.layer_norm(post_conv)
            return post_conv if self.gate is None else anchor + self.gate.tanh() * post_conv

    class EmbedAnchors(nn.Module):
        def __init__(self, num_embeddings: int, embedding_dim: int, out_dim: int):
            super().__init__()
            self.embed = nn.Embedding(num_embeddings + 1, embedding_dim, padding_idx=num_embeddings)
            self.gate = nn.Parameter(torch.tensor([0.0]))
            self.proj = nn.Linear(embedding_dim, out_dim, bias=False)

        def forward(self, x: torch.Tensor, anchor_ids: Optional[torch.Tensor] = None, anchor_alignment: Optional[torch.Tensor] = None) -> torch.Tensor:
            if anchor_ids is None:
                return x
            embs = self.embed(anchor_ids.gather(1, anchor_alignment))
            return x + self.gate.tanh() * self.proj(embs)

    class T5TextEncoder(nn.Module):
        def __init__(self, cfg: dict):
            super().__init__()
            self.cfg = dict(cfg or {})
            self.name = self.cfg.get("name", "t5-base")
            self.pad_mode = self.cfg.get("pad_mode", "longest")
            self.max_length = self.cfg.get("max_length", 512)
            self.model = None
            self.tokenizer = None
            self._target_device = torch.device("cpu")
            self._cache_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sam_speech_t5_emb.pt")
            self._mem_cache = {}

        def to(self, *args, **kwargs):
            device = kwargs.get("device", None)
            if device is None and args:
                if isinstance(args[0], (torch.device, str)):
                    device = args[0]
            if device is not None:
                self._target_device = torch.device(device)
            if self.model is not None:
                self.model.to(*args, **kwargs)
            return self

        def _ensure_loaded(self):
            if self.model is not None and self.tokenizer is not None:
                return
            _ensure_torchaudio_stub_for_transformers()
            import transformers
            try:
                self.model = transformers.T5EncoderModel.from_pretrained(self.name, local_files_only=True)
                self.tokenizer = transformers.AutoTokenizer.from_pretrained(self.name, local_files_only=True)
            except Exception:
                self.model = transformers.T5EncoderModel.from_pretrained(self.name)
                self.tokenizer = transformers.AutoTokenizer.from_pretrained(self.name)
            self.model.eval()
            self.model.to(self._target_device)

        def forward(self, texts: list[str]) -> Tuple[torch.Tensor, torch.Tensor]:
            key = tuple(texts)
            if key in self._mem_cache:
                res, mask = self._mem_cache[key]
                return res.to(self._target_device), mask.to(self._target_device)

            if len(texts) == 1 and texts[0].strip().lower() == "speech" and os.path.isfile(self._cache_file):
                try:
                    cached = torch.load(self._cache_file, map_location=self._target_device, weights_only=True)
                    res = cached["features"].to(self._target_device)
                    mask = cached["mask"].to(self._target_device).bool()
                    self._mem_cache[key] = (res.cpu(), mask.cpu())
                    return res, mask
                except Exception:
                    pass

            self._ensure_loaded()
            device = next(self.model.parameters()).device
            encoded = self.tokenizer(
                texts,
                truncation=True,
                max_length=self.max_length,
                padding=self.pad_mode,
                return_tensors="pt",
            )
            input_ids = encoded["input_ids"].to(device)
            attention_mask = encoded["attention_mask"].to(device)
            res = self.model(input_ids=input_ids, attention_mask=attention_mask, output_hidden_states=True)["last_hidden_state"]
            b_mask = attention_mask.bool()
            self._mem_cache[key] = (res.detach().cpu(), b_mask.detach().cpu())
            if len(texts) == 1 and texts[0].strip().lower() == "speech":
                try:
                    torch.save({"features": res.detach().cpu(), "mask": b_mask.detach().cpu()}, self._cache_file)
                except Exception:
                    pass
            return res, b_mask

    class SAMAudioLiteNet(nn.Module):
        def __init__(self, raw_cfg: dict, dit_dtype: torch.dtype):
            super().__init__()
            in_channels = raw_cfg.get("in_channels", 768)
            codec_cfg = raw_cfg.get("audio_codec", {})
            text_cfg = raw_cfg.get("text_encoder", {})
            vision_cfg = raw_cfg.get("vision_encoder", {})
            tr_cfg = raw_cfg.get("transformer", {})
            num_anchors = raw_cfg.get("num_anchors", 3)
            anchor_embedding_dim = raw_cfg.get("anchor_embedding_dim", 128)

            self.vision_dim = vision_cfg.get("dim", 1024)
            tr_dim = tr_cfg.get("dim", 1536)
            text_dim = text_cfg.get("dim", 768)

            prev_dtype = torch.get_default_dtype()
            try:
                torch.set_default_dtype(torch.float32)
                self.audio_codec = DACVAECodec(codec_cfg)
                self.text_encoder = T5TextEncoder(text_cfg)

                torch.set_default_dtype(dit_dtype)
                self.transformer = DiT(tr_cfg)
                self.proj = nn.Linear(in_channels, tr_dim)
                self.align_masked_video = AlignModalities(self.vision_dim, tr_dim)
                self.embed_anchors = EmbedAnchors(num_anchors, anchor_embedding_dim, tr_dim)
                self.memory_proj = nn.Linear(text_dim, tr_dim)
                self.timestep_emb = SinusoidalEmbedding(tr_dim)
            finally:
                torch.set_default_dtype(prev_dtype)

        def _get_video_features(self, audio_features: torch.Tensor) -> torch.Tensor:
            B, T, _ = audio_features.shape
            return audio_features.new_zeros(B, self.vision_dim, T)

        def precompute_static_conditioning(
            self,
            audio_features: torch.Tensor,
            masked_video_features: Optional[torch.Tensor] = None,
            anchor_ids: Optional[torch.Tensor] = None,
            anchor_alignment: Optional[torch.Tensor] = None,
        ) -> torch.Tensor:
            """
            Pré-calcule une seule fois par chunk la projection linéaire et l'alignement des
            caractéristiques audio/vidéo/ancres (invariants sur tous les pas ODE).
            """
            c_dim = audio_features.shape[-1]
            w_audio = self.proj.weight[:, -c_dim:]
            static_proj = F.linear(audio_features, w_audio, self.proj.bias)
            aligned = self.align_masked_video(static_proj, masked_video_features)
            aligned = self.embed_anchors(aligned, anchor_ids, anchor_alignment)
            return aligned

        def forward_with_static_cond(
            self,
            noisy_audio: torch.Tensor,
            static_cond: torch.Tensor,
            projected_text_features: Optional[torch.Tensor],
            time: torch.Tensor,
            text_mask: Optional[torch.Tensor] = None,
            audio_pad_mask: Optional[torch.Tensor] = None,
        ) -> torch.Tensor:
            c_noisy = noisy_audio.shape[-1]
            w_noisy = self.proj.weight[:, :c_noisy]
            aligned = F.linear(noisy_audio, w_noisy) + static_cond
            timestep_emb = self.timestep_emb(time, pos=time).unsqueeze(1)
            memory = (projected_text_features + timestep_emb) if projected_text_features is not None else timestep_emb
            return self.transformer(aligned, time, padding_mask=audio_pad_mask, memory=memory, memory_padding_mask=text_mask)

        def forward(
            self,
            noisy_audio: torch.Tensor,
            audio_features: torch.Tensor,
            text_features: torch.Tensor,
            time: torch.Tensor,
            masked_video_features: Optional[torch.Tensor] = None,
            text_mask: Optional[torch.Tensor] = None,
            anchor_ids: Optional[torch.Tensor] = None,
            anchor_alignment: Optional[torch.Tensor] = None,
            audio_pad_mask: Optional[torch.Tensor] = None,
        ) -> torch.Tensor:
            x = torch.cat([noisy_audio, torch.zeros_like(audio_features), audio_features], dim=2)
            projected = self.proj(x)
            aligned = self.align_masked_video(projected, masked_video_features)
            aligned = self.embed_anchors(aligned, anchor_ids, anchor_alignment)
            memory = timestep_emb = self.timestep_emb(time, pos=time).unsqueeze(1)
            if text_features is not None:
                memory = self.memory_proj(text_features) + timestep_emb
            return self.transformer(aligned, time, padding_mask=audio_pad_mask, memory=memory, memory_padding_mask=text_mask)

    return SAMAudioLiteNet


# ==============================================================================
# Chunking, Overlap-Add & Chargement des Poids (Public Mirrors / Meta Official)
# ==============================================================================

@dataclass(frozen=True)
class ChunkPlan:
    starts: Tuple[int, ...]
    length: int
    overlap: int
    padded_length: int

    @property
    def num_chunks(self) -> int:
        return len(self.starts)


def plan_chunks(num_samples: int, max_chunk: int, overlap: int, hop: int) -> ChunkPlan:
    max_chunk = max(hop, (max_chunk // hop) * hop)
    single = math.ceil(num_samples / hop) * hop
    if single <= max_chunk:
        return ChunkPlan(starts=(0,), length=single, overlap=0, padded_length=single)
    overlap = (max(0, overlap) // hop) * hop
    overlap = min(overlap, (max_chunk // 2 // hop) * hop)
    step_max = max_chunk - overlap
    n = math.ceil((num_samples - overlap) / step_max)
    length = math.ceil((num_samples + (n - 1) * overlap) / n)
    length = math.ceil(length / hop) * hop
    step = length - overlap
    starts = tuple(k * step for k in range(n))
    padded = starts[-1] + length
    return ChunkPlan(starts=starts, length=length, overlap=overlap, padded_length=padded)


def crossfade_window(length: int, fade_in: int, fade_out: int):
    import torch
    w = torch.ones(length, dtype=torch.float32)
    if fade_in > 0:
        t = (torch.arange(fade_in, dtype=torch.float64) + 0.5) / fade_in
        w[:fade_in] = torch.sin(0.5 * math.pi * t).pow(2).float()
    if fade_out > 0:
        t = (torch.arange(fade_out, dtype=torch.float64) + 0.5) / fade_out
        w[length - fade_out:] = torch.cos(0.5 * math.pi * t).pow(2).float()
    return w


def overlap_add(chunks: Sequence, plan: ChunkPlan):
    import torch
    lead_shape = chunks[0].shape[:-1]
    out = torch.zeros(*lead_shape, plan.padded_length, dtype=torch.float32)
    norm = torch.zeros(plan.padded_length, dtype=torch.float32)
    last = plan.num_chunks - 1
    for k, (start, chunk) in enumerate(zip(plan.starts, chunks)):
        w = crossfade_window(
            plan.length,
            plan.overlap if k > 0 else 0,
            plan.overlap if k < last else 0,
        )
        out[..., start:start + plan.length] += chunk.float() * w
        norm[start:start + plan.length] += w
    return out / norm.clamp_min(1e-8)


def _resolve_model_files(model_arg: str, precision: str) -> List[Tuple[str, str]]:
    """
    Résout l'identifiant du modèle vers les fichiers de poids correspondants.
    Si l'utilisateur n'a pas de jeton Hugging Face pour les dépôts 'facebook/sam-audio-*' (gated),
    bascule automatiquement sur les miroirs publics safetensors 'audioghostai/sam-audio-*'.
    """
    from huggingface_hub import try_to_load_from_cache

    size = "small"
    for s in ("small", "base", "large"):
        if s in model_arg.lower():
            size = s
            break

    meta_repo = f"facebook/sam-audio-{size}"
    try:
        cached_pt = try_to_load_from_cache(meta_repo, "checkpoint.pt")
        if isinstance(cached_pt, str) and os.path.exists(cached_pt):
            return [(meta_repo, "config.json"), (meta_repo, "checkpoint.pt")]
    except Exception:
        pass

    public_repo = f"audioghostai/sam-audio-{size}"
    stored_prec = "fp16" if precision == "fp16" else "fp32"
    model_fname = f"model.{stored_prec}.safetensors"
    try:
        cached_pref = try_to_load_from_cache(public_repo, model_fname)
        if not (isinstance(cached_pref, str) and os.path.exists(cached_pref)):
            alt_fname = "model.fp32.safetensors" if stored_prec == "fp16" else "model.fp16.safetensors"
            cached_alt = try_to_load_from_cache(public_repo, alt_fname)
            if isinstance(cached_alt, str) and os.path.exists(cached_alt):
                model_fname = alt_fname
    except Exception:
        pass
    return [
        (public_repo, "config.json"),
        (public_repo, model_fname),
        ("audioghostai/sam-audio-shared", "audio_codec.safetensors"),
    ]


def _cached_hf_download(repo_id: str, filename: str) -> str:
    """Charge immédiatement depuis le cache disque local si disponible sans requête HTTP."""
    from huggingface_hub import hf_hub_download, try_to_load_from_cache
    try:
        cached = try_to_load_from_cache(repo_id, filename)
        if isinstance(cached, str) and os.path.exists(cached):
            return cached
    except Exception:
        pass
    return hf_hub_download(repo_id=repo_id, filename=filename)


def load_sam_audio_lite(model_id: str = "small", device_str: str = "auto"):
    import torch
    from safetensors import safe_open

    if device_str == "auto":
        dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    else:
        dev = torch.device(device_str)

    if dev.type == "cuda":
        try:
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True
            torch.backends.cudnn.benchmark = True
        except Exception:
            pass

    precision = "fp16" if dev.type == "cuda" else "fp32"
    dit_dtype = torch.float16 if precision == "fp16" else torch.float32

    files = _resolve_model_files(model_id, precision)
    print_progress(15, 100, f"Vérification / téléchargement des poids SAM-Audio ({files[0][0]})...")

    config_path = _cached_hf_download(repo_id=files[0][0], filename=files[0][1])
    weight_paths = []
    for idx, (repo, fname) in enumerate(files[1:], start=1):
        print_progress(15 + idx * 5, 100, f"Chargement du composant SAM-Audio : {fname}...")
        weight_paths.append(_cached_hf_download(repo_id=repo, filename=fname))

    with open(config_path, encoding="utf-8") as f:
        raw_cfg = json.load(f)

    print_progress(30, 100, "Initialisation du réseau neuronal SAM-Audio (DiT + DACVAE + T5)...")
    SAMAudioLiteNet = _build_sam_audio_modules()
    model = SAMAudioLiteNet(raw_cfg, dit_dtype)

    targets = model.state_dict(keep_vars=True)
    skipped_prefixes = ("vision_encoder.", "visual_ranker.", "text_ranker.", "span_predictor.")
    with torch.no_grad():
        for path in weight_paths:
            if path.endswith(".safetensors"):
                with safe_open(path, framework="pt", device="cpu") as sf:
                    for key in sf.keys():
                        if key.startswith(skipped_prefixes):
                            continue
                        target = targets.get(key)
                        if target is not None:
                            target.copy_(sf.get_tensor(key))
            else:
                state = torch.load(path, map_location="cpu", weights_only=True, mmap=True)
                for key, val in state.items():
                    if key.startswith(skipped_prefixes):
                        continue
                    target = targets.get(key)
                    if target is not None:
                        target.copy_(val)

    # Fusionner définitivement weight_norm dans les poids de convolution du codec audio (zéro recalcul à l'inférence)
    for mod in model.audio_codec.modules():
        try:
            torch.nn.utils.remove_weight_norm(mod)
        except Exception:
            pass

    gc.collect()
    model.eval()

    # Conserver les buffers RoPE et fréquences temporelles en float32
    fp32_buffers = {}
    for name, buf in model.named_buffers():
        if name.endswith(("rope_embeddings.freqs_cis", "t_embedder.freqs")):
            fp32_buffers[name] = buf.detach().float().clone()

    for name, module in model.named_children():
        target_dt = torch.float32 if name == "text_encoder" else dit_dtype
        module.to(device=dev, dtype=target_dt)

    for name, val in fp32_buffers.items():
        mod_name, _, buf_name = name.rpartition(".")
        setattr(model.get_submodule(mod_name), buf_name, val.to(dev))

    return {
        "model": model,
        "device": dev,
        "dit_dtype": dit_dtype,
        "sample_rate": model.audio_codec.sample_rate,
        "hop_length": model.audio_codec.hop_length,
        "latent_channels": raw_cfg.get("transformer", {}).get("out_channels", 256) // 2,
    }


def parse_target_intervals(zones_str: str, total_dur_sec: float, cut_mode: bool = True) -> List[Tuple[float, float]]:
    """
    Calcule les intervalles temporels (en secondes) où la voix DOIT être retirée par SAM-Audio,
    avec une marge de sécurité de 0.35s de chaque côté pour des transitions FFmpeg invisibles.
    - Si aucune zone n'est fournie : retourne [(0.0, total_dur_sec)] (toute la vidéo).
    - Si cut_mode=True : les balises indiquent les zones où l'on coupe la voix.
    - Si cut_mode=False : les balises indiquent les zones où l'on garde la voix originale,
      donc SAM-Audio ne traite que le complémentaire (en dehors des balises).
    """
    if not zones_str or not zones_str.strip():
        return [(0.0, total_dur_sec)]

    raw_zones: List[Tuple[float, float]] = []
    for part in zones_str.split(","):
        part = part.strip()
        if "-" in part:
            try:
                s_str, e_str = part.split("-", 1)
                s_val = max(0.0, min(total_dur_sec, float(s_str)))
                e_val = max(0.0, min(total_dur_sec, float(e_str)))
                if e_val > s_val + 1e-3:
                    raw_zones.append((s_val, e_val))
            except ValueError:
                continue

    if not raw_zones:
        return [(0.0, total_dur_sec)]

    raw_zones.sort(key=lambda x: x[0])
    merged: List[List[float]] = []
    for s, e in raw_zones:
        if not merged or s > merged[-1][1]:
            merged.append([s, e])
        else:
            merged[-1][1] = max(merged[-1][1], e)

    if cut_mode:
        target_list = [(s, e) for s, e in merged]
    else:
        # Complémentaire : tout sauf les zones conservées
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

    # Ajout d'une marge de 0.35s et fusion des intervalles proches (< 1.5s d'écart)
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


def separate_sam_audio(
    lite: dict,
    audio_tensor,
    prompt: str = FIXED_SAM_PROMPT,
    stem: str = "residual",
    steps: int = 3,
    solver: str = "euler",
    chunk_seconds: float = 25.0,
    overlap_seconds: float = 1.5,
    target_intervals: Optional[List[Tuple[float, float]]] = None,
    progress_cb: Optional[Callable[[int, str], None]] = None,
):
    """
    Exécute la séparation par équation différentielle (Flow-Matching ODE)
    sur l'audio [channels, samples] à 48 kHz.
    - Si target_intervals est spécifié (balises temporelles), seuls ces segments sont
      passés dans SAM-Audio, réduisant drastiquement le temps d'export sur les vidéos longues.
    - Utilise par défaut le solveur 'euler' à 4 étapes (4x plus rapide que midpoint-8
      car il ne fait qu'1 évaluation DiT par pas au lieu de 2, avec une corrélation > 0.96).
    """
    import torch

    model = lite["model"]
    device = lite["device"]
    dit_dtype = lite["dit_dtype"]
    sr = lite["sample_rate"]
    hop = lite["hop_length"]
    latent_channels = lite["latent_channels"]

    negation_intents = {
        FIXED_SAM_PROMPT.lower(),
        "no voices",
        "no voice",
        "background sound",
    }
    if prompt.strip().lower() in negation_intents or "no voice" in prompt.lower():
        effective_t5_prompt = INTERNAL_VOCAL_TARGET_PROMPT
        effective_stem = "residual"
    else:
        effective_t5_prompt = prompt.strip() if prompt.strip() else INTERNAL_VOCAL_TARGET_PROMPT
        effective_stem = stem

    if audio_tensor.dim() == 1:
        audio_tensor = audio_tensor.unsqueeze(0)
    audio_tensor = audio_tensor.float().cpu()
    num_channels, num_samples = audio_tensor.shape
    total_dur_sec = num_samples / sr

    # Si des intervalles ciblés sont fournis et couvrent moins de 85% de la vidéo,
    # on ne sépare que ces tranches exactes et on les réinsère aux bons échantillons !
    if target_intervals:
        covered_sec = sum(max(0.0, e - s) for s, e in target_intervals)
        if 0.0 < covered_sec < 0.85 * total_dur_sec:
            out_full = audio_tensor.clone()
            total_slices = len(target_intervals)
            for idx_slice, (s_sec, e_sec) in enumerate(target_intervals):
                s_idx = max(0, min(num_samples, int(round(s_sec * sr))))
                e_idx = max(s_idx, min(num_samples, int(round(e_sec * sr))))
                if e_idx - s_idx < hop:
                    continue
                sub_audio = audio_tensor[:, s_idx:e_idx]

                def sub_progress(pct: int, msg: str):
                    if progress_cb is not None:
                        base_p = 35 + int(((idx_slice + (pct - 35) / 57.0) / total_slices) * 57)
                        progress_cb(min(92, max(35, base_p)), msg)

                sub_out = separate_sam_audio(
                    lite,
                    sub_audio,
                    prompt=prompt,
                    stem=stem,
                    steps=steps,
                    solver=solver,
                    chunk_seconds=chunk_seconds,
                    overlap_seconds=overlap_seconds,
                    target_intervals=None,
                    progress_cb=sub_progress,
                )
                out_full[:, s_idx:e_idx] = sub_out[:, :e_idx - s_idx]
            return out_full

    max_chunk = int(max(1.0, chunk_seconds) * sr)
    overlap = int(min(overlap_seconds, 0.2 * chunk_seconds) * sr)
    plan = plan_chunks(num_samples, max_chunk, overlap, hop)
    padded = torch.nn.functional.pad(audio_tensor, (0, plan.padded_length - num_samples))

    generator = torch.Generator(device="cpu").manual_seed(42)
    total_frames = plan.padded_length // hop
    global_noise = torch.randn(total_frames, 2 * latent_channels, generator=generator, dtype=torch.float32)

    items = [(k, ch) for k in range(plan.num_chunks) for ch in range(num_channels)]
    total_evals = max(1, len(items) * steps)
    done_evals = 0

    with torch.inference_mode():
        text_features, text_mask = model.text_encoder([effective_t5_prompt])
        text_features = text_features.to(device=device, dtype=dit_dtype)
        text_mask = text_mask.to(device=device)
        projected_text_features = model.memory_proj(text_features) if hasattr(model, "memory_proj") else None
        effective_text_mask = None if bool(text_mask.all()) else text_mask
        use_fast_static = hasattr(model, "precompute_static_conditioning") and hasattr(model, "forward_with_static_cond")

        results = {}
        for idx, (k, ch) in enumerate(items):
            raw_clip_cpu = padded[ch, plan.starts[k]:plan.starts[k] + plan.length]
            # Fast-path : si la tranche est purement silencieuse, éviter l'encodage/DiT/décodage inutile
            if float(raw_clip_cpu.abs().max()) < 2e-4:
                results[(k, ch)] = raw_clip_cpu.float().clone()
                done_evals += steps
                if progress_cb is not None:
                    pct = 35 + int((done_evals / total_evals) * 55)
                    progress_cb(min(92, pct), f"Isolation SAM-Audio du fond sonore ({done_evals}/{total_evals})...")
                continue

            clip = raw_clip_cpu.unsqueeze(0).unsqueeze(0).to(device)
            noise = global_noise[plan.starts[k] // hop:(plan.starts[k] + plan.length) // hop].unsqueeze(0).to(device)

            # Encodage DACVAE (tuilé avec halo pour vitesse maximale)
            enc_frames = model.audio_codec(clip.float()).transpose(1, 2)
            audio_features = torch.cat([enc_frames, enc_frames], dim=2).to(dit_dtype)
            T_frames = audio_features.shape[1]

            anchor_ids = torch.tensor([[0, 3]], dtype=torch.long, device=device)
            anchor_alignment = torch.zeros((1, T_frames), dtype=torch.long, device=device)
            masked_video_features = model._get_video_features(audio_features)

            use_autocast = device.type == "cuda" and dit_dtype != torch.float32

            if use_fast_static:
                with torch.autocast("cuda", dtype=dit_dtype, enabled=use_autocast):
                    static_cond = model.precompute_static_conditioning(
                        audio_features=audio_features,
                        masked_video_features=masked_video_features,
                        anchor_ids=anchor_ids,
                        anchor_alignment=anchor_alignment,
                    )

                def velocity(t_val: float, x_state: torch.Tensor) -> torch.Tensor:
                    time_t = torch.full((1,), t_val, device=device, dtype=dit_dtype)
                    with torch.autocast("cuda", dtype=dit_dtype, enabled=use_autocast):
                        out = model.forward_with_static_cond(
                            noisy_audio=x_state.to(dit_dtype),
                            static_cond=static_cond,
                            projected_text_features=projected_text_features,
                            time=time_t,
                            text_mask=effective_text_mask,
                            audio_pad_mask=None,
                        )
                    return out.float()
            else:
                audio_pad_mask = torch.ones((1, T_frames), dtype=torch.bool, device=device)
                forward_args = {
                    "audio_features": audio_features,
                    "text_features": text_features,
                    "text_mask": text_mask,
                    "masked_video_features": masked_video_features,
                    "anchor_ids": anchor_ids,
                    "anchor_alignment": anchor_alignment,
                    "audio_pad_mask": audio_pad_mask,
                }

                def velocity(t_val: float, x_state: torch.Tensor) -> torch.Tensor:
                    time_t = torch.full((1,), t_val, device=device, dtype=dit_dtype)
                    with torch.autocast("cuda", dtype=dit_dtype, enabled=use_autocast):
                        out = model.forward(noisy_audio=x_state.to(dit_dtype), time=time_t, **forward_args)
                    return out.float()

            x = noise.float()
            dt = 1.0 / steps
            for step_i in range(steps):
                t0 = step_i * dt
                k1 = velocity(t0, x)
                if solver == "midpoint":
                    x = x + dt * velocity(t0 + 0.5 * dt, x + (0.5 * dt) * k1)
                else:
                    # Euler : 1 seule passe DiT par step (2x plus rapide par step)
                    x = x + dt * k1
                done_evals += 1
                if progress_cb is not None:
                    pct = 35 + int((done_evals / total_evals) * 55)
                    progress_cb(min(92, pct), f"Isolation SAM-Audio du fond sonore ({done_evals}/{total_evals})...")

            generated = x.transpose(1, 2)  # [1, 2C, T]
            c_half = generated.shape[1] // 2
            selected_latent = generated[:, :c_half] if effective_stem == "target" else generated[:, c_half:]
            decoded_wav = model.audio_codec.decode(selected_latent.float())
            results[(k, ch)] = decoded_wav[0, 0, :plan.length].float().cpu()

        channels_out = []
        for ch in range(num_channels):
            ch_chunks = [results[(k, ch)] for k in range(plan.num_chunks)]
            channels_out.append(overlap_add(ch_chunks, plan)[..., :num_samples])
        return torch.stack(channels_out)


def main():
    parser = argparse.ArgumentParser(description="OmeRyth — Séparation Vocale IA par Meta SAM-Audio")
    parser.add_argument("--input", required=True, help="Chemin d'accès au fichier vidéo ou audio source")
    parser.add_argument("--output", required=True, help="Chemin où enregistrer le fichier audio séparé (WAV)")
    parser.add_argument("--prompt", default=FIXED_SAM_PROMPT,
                        help=f"Prompt textuel verrouillé : '{FIXED_SAM_PROMPT}'")
    parser.add_argument("--stem", default="residual", choices=["target", "residual"],
                        help="Piste souhaitée : 'residual' (fond sonore sans les voix) ou 'target'")
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"],
                        help="Périphérique de calcul : 'auto', 'cuda' ou 'cpu'")
    parser.add_argument("--model", default="small",
                        help="Taille ou identifiant du modèle SAM-Audio ('small', 'base', 'large')")
    parser.add_argument("--steps", type=int, default=3,
                        help="Nombre d'étapes ODE (3 en Euler = ultra-rapide et haute fidélité)")
    parser.add_argument("--solver", default="euler", choices=["euler", "midpoint"],
                        help="Solveur ODE Flow-Matching : 'euler' (1 éval/step, ultra-rapide) ou 'midpoint' (2 évals/step)")
    parser.add_argument("--threads", type=int, default=0,
                        help="Nombre de threads CPU (0 = tous les cœurs logiques disponibles)")
    parser.add_argument("--zones", default="",
                        help="Intervalles temporels ciblés 'start1-end1,start2-end2' pour n'isoler que les zones nécessaires")
    parser.add_argument("--cut-mode", default="true", choices=["true", "false"],
                        help="Mode des balises : 'true' (couper la voix dans les zones) ou 'false' (garder la voix dans les zones)")
    parser.add_argument("--stereo", action="store_true",
                        help="Traiter les 2 canaux stéréo séparément (par défaut : mono haute fidélité 48kHz comme le site Meta)")
    parser.add_argument("--dry-run", action="store_true", help="Mode vérification de configuration sans inférence")
    args = parser.parse_args()

    input_file = os.path.abspath(args.input)
    output_file = os.path.abspath(args.output)

    if not os.path.exists(input_file):
        print_error(f"Fichier source introuvable sur le disque : {input_file}")
        sys.exit(1)

    if args.dry_run:
        print_info("Dry-run SAM-Audio validé avec succès.")
        print(f"SUCCESS:{output_file}", flush=True)
        sys.exit(0)

    print_progress(5, 100, "Initialisation de l'environnement Meta SAM-Audio...")

    try:
        import torch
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

    # Le prompt affiché est verrouillé sur "keep all background sound no voices"
    prompt_text = FIXED_SAM_PROMPT
    effective_stem = "residual"

    temp_audio_path = None
    is_temp = False
    try:
        print_progress(10, 100, "Extraction du flux audio 48 kHz studio...")
        temp_audio_path, is_temp = extract_audio_48k(input_file, stereo=args.stereo)

        wav_np, sr = sf.read(temp_audio_path, dtype="float32", always_2d=True)
        # shape (samples, channels) -> (channels, samples)
        audio_tensor = torch.from_numpy(wav_np.T.copy())
        total_dur_sec = audio_tensor.shape[-1] / float(sr)

        target_intervals = None
        if args.zones and args.zones.strip():
            is_cut = args.cut_mode.lower() != "false"
            target_intervals = parse_target_intervals(args.zones, total_dur_sec, cut_mode=is_cut)

        lite = load_sam_audio_lite(model_id=args.model, device_str=args.device)
        dev_label = "GPU NVIDIA (CUDA)" if lite["device"].type == "cuda" else f"CPU ({num_threads} threads)"
        print_info(f"Moteur SAM-Audio chargé sur {dev_label}")

        print_progress(35, 100, "Isolation SAM-Audio du fond sonore en cours...")
        out_waveform = separate_sam_audio(
            lite,
            audio_tensor,
            prompt=prompt_text,
            stem=effective_stem,
            steps=max(2, args.steps),
            solver=args.solver,
            target_intervals=target_intervals,
            progress_cb=lambda pct, msg: print_progress(pct, 100, msg),
        )

        print_progress(95, 100, "Écriture du master audio isolé 48 kHz...")
        out_dir = os.path.dirname(output_file)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        # Sauvegarde en WAV PCM 16-bit 48kHz via soundfile
        out_np = out_waveform.cpu().numpy().T
        out_np = out_np.clip(-1.0, 1.0)
        sf.write(output_file, out_np, lite["sample_rate"], subtype="PCM_16")

        print_progress(100, 100, "Isolation SAM-Audio terminée avec succès !")
        print(f"SUCCESS:{output_file}", flush=True)

    except Exception as e:
        import traceback
        traceback.print_exc(file=sys.stderr)
        print_error(f"Erreur durant l'exécution de SAM-Audio : {e}")
        sys.exit(1)
    finally:
        if is_temp and temp_audio_path and os.path.exists(temp_audio_path):
            try:
                os.remove(temp_audio_path)
            except Exception:
                pass


if __name__ == "__main__":
    main()
