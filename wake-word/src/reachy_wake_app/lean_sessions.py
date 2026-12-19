# Copied from /workspace/reachy/wake_runner/lean_sessions.py (Dec 14, 2026); only the imports were changed to package-relative.
"""lean_sessions.py: make openWakeWord's ONNX sessions share weights and skip the CPU memory arena.
openWakeWord creates 3 InferenceSessions per Model (melspectrogram, embedding, classifier). The shadow
rescuer holds many Model instances, and with default settings each one costs ~30 MB plus arena growth.
Here identical model paths share one session, and sessions are created without the CPU memory arena or
memory pattern, which cuts memory a lot for a small speed cost. Call enable() before creating Models."""
import onnxruntime as ort
_orig = ort.InferenceSession
_shared = {}

def _lean_shared(path_or_bytes, *a, **k):
    key = path_or_bytes if isinstance(path_or_bytes, str) else id(path_or_bytes)
    if key not in _shared:
        so = ort.SessionOptions()
        so.inter_op_num_threads = 1
        so.intra_op_num_threads = 1
        so.enable_cpu_mem_arena = False
        so.enable_mem_pattern = False
        _shared[key] = _orig(path_or_bytes, sess_options=so, providers=["CPUExecutionProvider"])
    return _shared[key]

def enable():
    ort.InferenceSession = _lean_shared
    try:
        import openwakeword.utils as u
        u.ort.InferenceSession = _lean_shared
    except Exception:
        pass
    try:
        import openwakeword.model as m
        m.ort.InferenceSession = _lean_shared
    except Exception:
        pass
