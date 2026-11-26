import os
import subprocess
import sys
import unittest
import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bs_roformer_worker as brw


class TestBsRoformerWorker(unittest.TestCase):
    def test_cli_help(self):
        res = subprocess.run(
            [sys.executable, "whisperx_engine/bs_roformer_worker.py", "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)
        for flag in ("--input", "--output", "--stem", "--overlap", "--threads", "--zones", "--cut-mode"):
            self.assertIn(flag, res.stdout)

    def test_missing_input(self):
        res = subprocess.run(
            [sys.executable, "whisperx_engine/bs_roformer_worker.py", "--output", "dummy.wav"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)

    def test_dry_run(self):
        res = subprocess.run(
            [
                sys.executable,
                "whisperx_engine/bs_roformer_worker.py",
                "--input",
                "whisperx_engine/demucs_worker.py",
                "--output",
                "dummy_bsr.wav",
                "--dry-run",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("dummy_bsr.wav", res.stdout)
        self.assertIn("SUCCESS:", res.stdout)

    def test_mini_bs_roformer_forward_and_rope_keys(self):
        model = brw.BSRoformer(
            dim=32,
            depth=1,
            stereo=True,
            num_stems=1,
            time_transformer_depth=1,
            freq_transformer_depth=1,
            freqs_per_bands=(512, 513),
            dim_head=16,
            heads=2,
            stft_n_fft=2048,
            stft_hop_length=441,
            stft_win_length=2048,
            mask_estimator_depth=1,
            mlp_expansion_factor=2,
        )
        sd_keys = list(model.state_dict().keys())
        self.assertTrue(any("rotary_embed.freqs" in k for k in sd_keys), "rotary_embed.freqs doit exister dans state_dict")
        self.assertEqual(sum(brw.DEFAULT_FREQS_PER_BANDS), 1025)
        self.assertEqual(brw.VIPERX_1297_CONFIG["model"]["stft_hop_length"], 441)

        # Vérifier la rotation entrelacée exacte de rotary-embedding-torch
        x = torch.tensor([[1.0, 2.0, 3.0, 4.0]])
        rot = brw.rotate_half(x)
        self.assertTrue(torch.allclose(rot, torch.tensor([[-2.0, 1.0, -4.0, 3.0]])))

        audio = torch.randn(1, 2, 4410)
        with torch.inference_mode():
            out = model(audio)
        self.assertEqual(tuple(out.shape), (1, 1, 2, 4410))
        self.assertTrue(torch.isfinite(out).all())

    def test_windowing_zones_and_no_vocals_subtraction(self):
        win = brw.windowing_array(100, 10)
        self.assertEqual(win.shape[0], 100)
        self.assertAlmostEqual(float(win[0]), 0.0, places=4)
        self.assertAlmostEqual(float(win[50]), 1.0, places=4)
        self.assertAlmostEqual(float(win[-1]), 0.0, places=4)

        intervals = brw.parse_target_intervals("2.0-4.0,10.0-12.0", 30.0, cut_mode=True)
        self.assertEqual(len(intervals), 2)
        self.assertAlmostEqual(intervals[0][0], 1.65, places=2)
        self.assertAlmostEqual(intervals[0][1], 4.35, places=2)

        class DummyVocalsModel(torch.nn.Module):
            def forward(self, x: torch.Tensor) -> torch.Tensor:
                # Retourne la moitié du signal comme piste vocale simulée [B, 1, 2, T]
                return (x * 0.4).unsqueeze(1)

        mix = torch.ones((2, 8820), dtype=torch.float32) * 0.5
        bundle = {
            "model": DummyVocalsModel(),
            "device": torch.device("cpu"),
            "sample_rate": 44100,
            "chunk_size": 4410,
        }
        no_vocals = brw.separate_bs_roformer(bundle, mix, stem="no_vocals", num_overlap=2)
        self.assertEqual(tuple(no_vocals.shape), (2, 8820))
        self.assertTrue(torch.allclose(no_vocals, mix * 0.6, atol=1e-4))

        vocals = brw.separate_bs_roformer(bundle, mix, stem="vocals", num_overlap=2)
        self.assertTrue(torch.allclose(vocals, mix * 0.4, atol=1e-4))


if __name__ == "__main__":
    unittest.main()
