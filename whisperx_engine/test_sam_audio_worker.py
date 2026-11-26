import subprocess
import sys
import unittest

class TestSamAudioWorkerCLI(unittest.TestCase):
    def test_cli_help(self):
        res = subprocess.run([sys.executable, "whisperx_engine/sam_audio_worker.py", "--help"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("--input", res.stdout)
        self.assertIn("--output", res.stdout)
        self.assertIn("--prompt", res.stdout)
        self.assertIn("--stem", res.stdout)
        normalized_out = " ".join(res.stdout.split())
        self.assertIn("keep all background sound no voices", normalized_out)

    def test_missing_input(self):
        res = subprocess.run([sys.executable, "whisperx_engine/sam_audio_worker.py", "--output", "test.wav"], capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)

    def test_dry_run(self):
        res = subprocess.run([sys.executable, "whisperx_engine/sam_audio_worker.py", "--input", "whisperx_engine/demucs_worker.py", "--output", "dummy.wav", "--dry-run"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("dummy.wav", res.stdout)
        self.assertIn("SUCCESS:", res.stdout)

    def test_fixed_prompt_and_architecture_loading(self):
        import whisperx_engine.sam_audio_worker as saw
        self.assertEqual(saw.FIXED_SAM_PROMPT, "keep all background sound no voices")
        self.assertEqual(saw.INTERNAL_VOCAL_TARGET_PROMPT, "speech")
        self.assertTrue(hasattr(saw, "load_sam_audio_lite"))
        self.assertTrue(hasattr(saw, "separate_sam_audio"))

    def test_progress_messages_do_not_expose_prompt(self):
        with open("whisperx_engine/sam_audio_worker.py", encoding="utf-8") as f:
            code = f.read()
        self.assertNotIn("print_progress(35, 100, f\"Isolation SAM-Audio en cours ('{prompt_text}')", code)
        self.assertNotIn("(prompt fixe :", code)

    def test_targeted_zones_and_fast_ode_options(self):
        import whisperx_engine.sam_audio_worker as saw
        self.assertTrue(hasattr(saw, "parse_target_intervals"))
        intervals = saw.parse_target_intervals("1.5-3.0,10.0-12.5", 20.0, True)
        self.assertEqual(len(intervals), 2)
        self.assertAlmostEqual(intervals[0][0], 1.15, places=2)
        self.assertAlmostEqual(intervals[0][1], 3.35, places=2)
        res = subprocess.run([sys.executable, "whisperx_engine/sam_audio_worker.py", "--help"], capture_output=True, text=True)
        self.assertIn("--zones", res.stdout)
        self.assertIn("--cut-mode", res.stdout)
        self.assertIn("--solver", res.stdout)
        self.assertIn("--threads", res.stdout)

if __name__ == "__main__":
    unittest.main()
