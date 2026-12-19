# Wake & Sleep Model Weights License Notice

The custom wake/sleep ONNX classifier models in this directory (`hey_reachy.onnx`, `sleep_reachy_v2.onnx`, and their `.onnx.data` weight files) were trained with openWakeWord's synthetic TTS (Piper) and open negative/background feature pipeline — no personal or family audio recordings were used.

Because openWakeWord's standard negative/validation feature datasets include non-commercial components (openWakeWord pretrained models are distributed under **CC BY-NC-SA 4.0**), treat these `.onnx` model files as **CC BY-NC-SA 4.0 (non-commercial)** unless you retrain them on strictly commercially licensed datasets.

All Python source code in this repository remains licensed under **Apache License 2.0**.
